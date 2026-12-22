import os
import asyncio

import numpy as np

from celery import Celery, Task, group
from celery.result import AsyncResult, GroupResult
from celery.app import trace
from kombu import Queue

from databoard_core.flows import CodingWorkflow
from databoard_core.flows import SummaryWorkflow
from databoard_core.flows import AnnoWorkflow
from databoard_core.flows import TripleWorkflow
from databoard_core.flows import ParseWorkflow
from databoard_core.flows import ImageWorkflow
from databoard_core.clients import ParserClient, ImageClient
from .files import resolveReference

# Remove data from log
trace.LOG_SUCCESS = """\
Task %(name)s[%(id)s] succeeded in %(runtime)ss\
"""

# Start Celery
jobsFolder = os.getenv('DATABOARD_JOBS_FOLDER', '/app/data/.jobs')
os.makedirs(jobsFolder, exist_ok=True)
brokerHost = os.getenv('RABBITMQ_HOST', 'rabbitmq')
brokerUrl = 'amqp://guest:guest@' + brokerHost
celery = Celery(
    'tasks',
    broker=brokerUrl,
    backend='file://' + jobsFolder
)

# Two lanes: a 'common' queue for regular work and a 'priority' queue with
# message priorities for priority users and borrowed single cases. Each worker
# consumes one lane, selected with the DATABOARD_WORKER_LANE env var (see the
# Dockerfile); on Kubernetes, spawn one pod per lane.
celery.conf.task_queues = (
    Queue('common', routing_key='common'),
    Queue('priority', routing_key='priority', queue_arguments={'x-max-priority': 10}),
)
celery.conf.task_default_queue = 'common'
celery.conf.task_default_priority = 0
celery.conf.task_acks_late = True
celery.conf.worker_prefetch_multiplier = 1


class InvalidRequest(ValueError):
    """
    The task request is invalid and the client has to correct it.
    """


async def getQueueLength():
    i = celery.control.inspect()
    scheduled = i.scheduled() or {}
    active = i.active() or {}

    scheduled_count = sum(len(tasks) for tasks in scheduled.values())
    active_count = sum(len(tasks) for tasks in active.values())

    return scheduled_count + active_count


# --- Status helpers -------------------------------------------------------

def _is_non_empty(value):
    if value is None:
        return False
    if isinstance(value, bool):
        return value
    if isinstance(value, float) and np.isnan(value):
        return False
    if isinstance(value, str):
        return value.strip() != ''
    return True


def _answer_state(answer):
    """
    The state of a single finished input.

    An answer with a non-empty db_status is considered failed. Both LLM and
    parse answers carry a db_status, so they share one status derivation.

    :param answer: One entry of a task's 'answers' list.
    :return: 'SUCCESS' or 'FAILURE'
    """
    if isinstance(answer, Exception):
        return 'FAILURE'
    if not isinstance(answer, dict):
        return 'SUCCESS'
    if _is_non_empty(answer.get('db_status')):
        return 'FAILURE'
    return 'SUCCESS'


# The db_* field names are the canonical ones. For backward compatibility, the
# LLM tasks expose them under the deprecated llm_* names in the HTTP response.
# New clients should use the db_* names.
_LEGACY_FIELDS = {
    'db_result': 'llm_result',
    'db_status': 'llm_status',
    'db_tokens': 'llm_tokens',
}


def _to_legacy_fields(answer):
    """Rename the db_* fields of an answer to the deprecated llm_* names."""
    if not isinstance(answer, dict):
        return answer
    legacy = dict(answer)
    for db_name, llm_name in _LEGACY_FIELDS.items():
        if db_name in legacy:
            legacy[llm_name] = legacy.pop(db_name)
    return legacy


def _aggregate(states):
    """
    Combine the states of a list of inputs into an overall state.

    :param states: A list of 'SUCCESS' and 'FAILURE'
    :return: 'SUCCESS', 'MIXED' or 'FAILURE'
    """
    failed = states.count('FAILURE')
    if failed == 0:
        return 'SUCCESS'
    if failed == len(states):
        return 'FAILURE'
    return 'MIXED'


def _derive_result_state(task_state, task_info):
    """
    Revise the state of a single task based on the answers it contains.

    An input with an error counts as failed. All inputs failed means
    FAILURE, some inputs failed means MIXED.

    :param task_state: The state reported by the backend.
    :param task_info: The task result.
    :return: The revised task state.
    """
    if task_state != 'SUCCESS' or not isinstance(task_info, dict):
        return task_state

    answers = task_info.get('answers')
    if not isinstance(answers, list) or len(answers) == 0:
        return task_state

    return _aggregate([_answer_state(row) for row in answers])


def _task_answers(task):
    """
    The per-input answers of a finished task.

    A task returns a dict with an 'answers' list, one entry per input.
    A task that returns a single result dict directly (older parse tasks)
    is treated as a list with a single answer.

    :return: A list of answers, or None if the task is not finished or
             did not return a usable result.
    """
    if not task.ready():
        return None

    info = task.info
    if isinstance(info, dict):
        answers = info.get('answers')
        if isinstance(answers, list):
            return answers
        return [info]
    return None


def _task_error(task):
    """The message of a crashed task, or None."""
    if isinstance(task.info, Exception):
        return str(task.info)
    return None


def _entries_for_task(task):
    """
    The per-input entries of a single task of a group.

    A finished task contributes one entry per answer. A pending task
    contributes a single PENDING entry. A crashed task a FAILURE entry.

    :return: A list of entries, each with a state and, when finished,
             a result.
    """
    if not task.ready():
        return [{'state': 'PENDING'}]

    answers = _task_answers(task)
    if answers is None:
        entry = {'state': 'FAILURE'}
        msg = _task_error(task)
        if msg is not None:
            entry['msg'] = msg
        return [entry]

    return [{'state': _answer_state(answer), 'result': answer} for answer in answers]


def _batch_entries(batch):
    """Flatten a group of tasks into per-input entries, in input order."""
    entries = []
    for task in batch.results:
        entries.extend(_entries_for_task(task))
    return entries


async def getBatchStatus(batch, wait=0, fmt='batch'):
    """
    Get the status of a batch of tasks (a group).

    :param batch: A GroupResult
    :param wait: If the batch is pending, maximum waiting seconds before
                 the function returns.
    :param fmt: The result format. 'batch' (default) returns the answers as a
                dict with an 'answers' key, one result per input. 'entries'
                returns one entry per input with its own state, including the
                entries already finished while the batch is still pending.
    :return: A dict with the overall state and the result.
    """
    if wait > 0:
        start_time = asyncio.get_event_loop().time()
        while (asyncio.get_event_loop().time() - start_time) < wait:
            if batch.ready():
                break
            await asyncio.sleep(0.5)

    entries = _batch_entries(batch)
    states = [entry['state'] for entry in entries]
    state = 'PENDING' if 'PENDING' in states else _aggregate(states)

    response = {
        'state': state,
        'task_id': batch.id
    }

    if fmt == 'entries':
        response['result'] = entries
    elif state != 'PENDING':
        response['result'] = {'answers': [entry.get('result') for entry in entries]}

    return response


async def getStatus(task_id, wait=0, fmt='batch'):
    """
    Get the task status.

    The id may identify a batch of tasks (a group) or a single task.

    :param task_id:
    :param wait: If the task is pending, maximum waiting seconds before
                 the function returns.
    :param fmt: The result format. 'batch' (default) returns the answers under
                an 'answers' key. 'entries' returns one entry per input with
                its own state.
    :return:
    """
    fmt = 'entries' if fmt == 'entries' else 'batch'

    # A group id queried as a single task would stay pending forever,
    # so check for groups first
    batch = GroupResult.restore(task_id, app=celery)
    if batch is not None:
        return await getBatchStatus(batch, wait, fmt)

    task = AsyncResult(task_id, app=celery)

    # Wait
    if wait > 0:
        start_time = asyncio.get_event_loop().time()
        while (asyncio.get_event_loop().time() - start_time) < wait:
            if task.state != 'PENDING':
                break
            await asyncio.sleep(0.5)

    taskState = _derive_result_state(task.state, task.info)
    response = {
        'state': taskState,
        'task_id': task.id
    }

    if taskState in ('SUCCESS', 'FAILURE', 'MIXED'):
        if isinstance(task.info, Exception):
            response['msg'] = str(task.info)
        elif isinstance(task.info, dict) and isinstance(task.info.get('answers'), list):
            legacy = bool(task.info.get('legacy'))
            if fmt == 'entries':
                response['result'] = [
                    {'state': _answer_state(answer),
                     'result': _to_legacy_fields(answer) if legacy else answer}
                    for answer in task.info['answers']
                ]
            elif legacy:
                response['result'] = {
                    'answers': [_to_legacy_fields(answer) for answer in task.info['answers']]
                }
            else:
                response['result'] = task.info
        else:
            response['result'] = task.info

    return response


class BaseTask(Task):
    # Request = MyRequest
    _wf = None
    _workflowClass = None

    # How the input is split into tasks:
    # None keeps the whole input in one task, 1 runs one task per input,
    # any larger value chunks the input into groups of that size.
    chunkSize = None

    # TODO: Do we need a custom prompt folder?
    promptFolder = os.getenv('PROMPT_FOLDER', '/app/coreresources/prompts')
    customPromptFolder = os.getenv('PROMPT_FOLDER', '/app/coreresources/prompts')
    cacheFolder = os.getenv('DATABOARD_CACHE_FOLDER', 'app/data/.cache')
    logFolder = os.getenv('DATABOARD_LOG_FOLDER', 'app/data/.logs')

    @property
    def wf(self):
        if self._wf is None:
            settings = {
                'promptFolder': self.promptFolder,
                'cacheFolder': self.cacheFolder,
                'logFolder': self.logFolder
            }
            self._wf = self._workflowClass(settings)
        return self._wf

    def validate(self, options):
        """
        Hook to validate a request before any task is started.

        Raise InvalidRequest to reject the request with status 400.
        """
        pass

    @classmethod
    def getModels(cls):
        """
        List the available models for this task.

        Tasks without a fixed model list (the LLM tasks) return None.

        :return: A list of model names, or None.
        """
        return None

    def prepareSettings(self, payloadOptions):
        workflowSettings = {}

        # Set prompt files
        if self._workflowClass is not None:
            prompts = payloadOptions.get('prompts')
            if prompts is not None and isinstance(prompts, dict):

                workflowSettings['userPrompt'] = prompts.get('user')
                workflowSettings['systemPrompt'] = prompts.get('system')
                workflowSettings['promptFolder'] = False

            elif prompts is not None:
                userPromptFile = self._workflowClass.promptPrefix + '_' + prompts + '_' + 'user' + '.txt'
                self.promptFolder = self.customPromptFolder
                if not os.path.exists(os.path.join(str(self.promptFolder), userPromptFile)):
                    raise ValueError('Unsupported prompt')

                systemPromptFile = self._workflowClass.promptPrefix + '_' + prompts + '_' + 'system' + '.txt'
                if not os.path.exists(os.path.join(str(self.promptFolder), systemPromptFile)):
                    raise ValueError('Unsupported prompt')

                workflowSettings['userPrompt'] = userPromptFile
                workflowSettings['systemPrompt'] = systemPromptFile
                workflowSettings['promptFolder'] = self.promptFolder

        # Disable reporting
        workflowSettings['reportCodings'] = False

        # Answer settings
        workflowSettings['rawAnswer'] = payloadOptions.get('raw', False)

        # Model and server settings
        for key in ['server', 'model', 'temperature']:
            if payloadOptions.get(key, None) is not None:
                workflowSettings[key] = payloadOptions.get(key, None)

        return workflowSettings


class SummarizeTask(BaseTask):
    _workflowClass = SummaryWorkflow

    def prepareSettings(self, payloadOptions):
        workflowSettings = super().prepareSettings(payloadOptions)
        ruleSettings = {
            'mode': payloadOptions.get('mode', 'single'),
            'rules': payloadOptions.get('rules', None)
        }
        return {**workflowSettings, **ruleSettings}

@celery.task(bind=True, base=SummarizeTask)
def summarize(self, data, options={}):
    options = self.prepareSettings(options)
    result = self.wf.dataToData(data, options)
    result = result.drop(['text'], axis=1)
    result = result.replace({np.nan: None, np.inf: None, -np.inf: None})
    result = result.to_dict('records')

    return {'answers': result, 'legacy': True}


class CodingTask(BaseTask):
    _workflowClass = CodingWorkflow

    def prepareSettings(self, payloadOptions):
        workflowSettings = super().prepareSettings(payloadOptions)
        ruleSettings = {
            'mode': payloadOptions.get('mode', 'single'),
            'rules': payloadOptions.get('rules', None)
        }
        return {**workflowSettings, **ruleSettings}


@celery.task(bind=True, base=CodingTask)
def coding(self, data, options={}):
    workflowSettings = self.prepareSettings(options)
    result = self.wf.dataToData(data, workflowSettings)
    result = result.drop(['text'], axis=1)
    result = result.replace({np.nan: None, np.inf: None, -np.inf: None})
    result = result.to_dict('records')

    return {'answers': result, 'legacy': True}

class AnnotateTask(BaseTask):
    _workflowClass = AnnoWorkflow

    def prepareSettings(self, payloadOptions):
        workflowSettings = super().prepareSettings(payloadOptions)
        ruleSettings = {
            'rules': payloadOptions.get('rules', None)
        }
        return {**workflowSettings, **ruleSettings}

@celery.task(bind=True, base=AnnotateTask)
def annotate(self, data, options={}):
    workflowSettings = self.prepareSettings(options)
    result = self.wf.dataToData(data, workflowSettings)
    result = result.drop(['text'], axis=1)
    result = result.replace({np.nan: None, np.inf: None, -np.inf: None})
    result = result.to_dict('records')

    return {'answers': result, 'legacy': True}


class TripleTask(BaseTask):
    _workflowClass = TripleWorkflow

@celery.task(bind=True, base=TripleTask)
def triples(self, data, options={}):
    workflowSettings = self.prepareSettings(options)
    result = self.wf.dataToData(data, workflowSettings)
    triples = self.wf.parseTriples(result.db_result)

    return {'answers': triples}


class ParseTask(BaseTask):
    _workflowClass = ParseWorkflow
    chunkSize = 1

    @classmethod
    def getModels(cls):
        return ParserClient.getModels()

    def prepareSettings(self, payloadOptions):
        return {
            'model': payloadOptions.get('model')
        }

    def validate(self, options):
        try:
            model = ParseWorkflow.getModel(options)
        except ValueError as error:
            raise InvalidRequest(str(error)) from error

        if not ParseWorkflow.hasModel(model):
            raise InvalidRequest(f"No parser for model '{model}'")

@celery.task(bind=True, base=ParseTask)
def parse(self, data, options={}):
    """
    Parse the input texts.

    :param data: A text or a list of texts.
    :param options: The parser model, for example 'dio'.
    :return: A dict with an 'answers' list. Each answer has the keys
             db_result and db_status.
    """
    workflowSettings = self.prepareSettings(options)
    results = self.wf.dataToData(data, workflowSettings)

    return {'answers': results}


class DetectTask(BaseTask):
    _workflowClass = ImageWorkflow
    chunkSize = 1
    materializeImages = True

    @classmethod
    def getModels(cls):
        return ImageClient.getModels()

    def prepareSettings(self, payloadOptions):
        return {
            'model': payloadOptions.get('model'),
            'conf': payloadOptions.get('conf'),
            'iou': payloadOptions.get('iou'),
            'maskconf': payloadOptions.get('maskconf'),
            'simplify': payloadOptions.get('simplify'),
            'rectify': payloadOptions.get('rectify'),
        }

    def validate(self, options):
        try:
            model = ImageWorkflow.getModel(options)
        except ValueError as error:
            raise InvalidRequest(str(error)) from error

        if not ImageWorkflow.hasModel(model):
            raise InvalidRequest(f"No model '{model}'")

    def imagePath(self, reference):
        """Resolve a file: reference to its path in the input data folder."""
        try:
            return resolveReference(reference)
        except ValueError as error:
            raise InvalidRequest(str(error)) from error


@celery.task(bind=True, base=DetectTask)
def detect(self, data, options={}):
    """
    Detect shapes in images.

    :param data: A filename or a list of filenames in the input data folder.
    :param options: The model name, for example 'lucia_yolo26s_lines'.
    :return: A dict with an 'answers' list. Each answer has the keys
             db_result (a JSON string of the detected shapes) and db_status.
    """
    workflowSettings = self.prepareSettings(options)
    names = [data] if isinstance(data, str) else data
    images = [self.imagePath(name) for name in names]
    results = self.wf.dataToData(images, workflowSettings)

    return {'answers': results}


def submit(task, inputs, options, tier='common'):
    """
    Start a task for the given inputs.

    The input is split into chunks when the task's chunkSize is set.
    A chunkSize of None keeps the whole input in one task, 1 runs one
    task per input, and any larger value chunks the input. The chunk
    tasks are bundled as a group and saved, so the group can be restored
    by its id.

    Tasks are routed to a lane based on the user's tier. Priority users
    always use the 'priority' queue. Other users use the 'common' queue,
    except for single cases, which may borrow the idle 'priority' lane.
    Within the priority lane, priority tasks (message priority 10) are
    delivered before borrowed single cases (priority 0).

    :param task: A celery task (worker.summarize, worker.parse, ...).
    :param inputs: A string or a list of strings.
    :param options: The task options.
    :param tier: The user's tier, 'common' or 'priority'.
    :return: An AsyncResult for a single task, or a GroupResult when
             split. Its id identifies the whole batch.
    :raises InvalidRequest: If the request is invalid.
    """
    inputs = [inputs] if isinstance(inputs, str) else inputs
    if len(inputs) == 0:
        raise InvalidRequest("No input")

    task.validate(options)

    single = len(inputs) == 1
    if tier == 'priority':
        queue, priority = 'priority', 10
    elif single:
        queue, priority = 'priority', 0
    else:
        queue, priority = 'common', 0

    chunkSize = task.chunkSize
    if chunkSize is None:
        return task.apply_async(args=(inputs, options), queue=queue, priority=priority)

    chunks = [inputs[i:i + chunkSize] for i in range(0, len(inputs), chunkSize)]
    batch = group(task.s(chunk, options) for chunk in chunks).apply_async(queue=queue, priority=priority)
    batch.save()
    return batch
