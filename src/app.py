from typing import Annotated, Dict, List, Optional, Tuple
from collections import defaultdict, deque
import time
import logging
from fastapi import FastAPI, Depends, Request, HTTPException, Response, Query, Body, UploadFile, File
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import OAuth2PasswordBearer, OAuth2PasswordRequestForm
from fastapi.templating import Jinja2Templates
from fastapi.staticfiles import StaticFiles
from fastapi.responses import HTMLResponse, RedirectResponse

from pydantic import conint
import json

from .jobs import worker, payloads, results
from .jobs import files as fileio
from .users import users

app = FastAPI()

logger = logging.getLogger(__name__)

# The available tasks, keyed by the 'task' field of a request. The worker
# decides whether to keep the input in one task or split it into chunks.
TASKS = {
    'summarize': worker.summarize,
    'coding': worker.coding,
    'triples': worker.triples,
    'annotate': worker.annotate,
    'parse': worker.parse,
    'detect': worker.detect,
}

# Authorization
accounts = users.Accounts()
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="token")
async def get_current_user(token: Annotated[str, Depends(oauth2_scheme)]):
    user = accounts.getCurrentUser(token)
    if user.disabled:
        raise HTTPException(status_code=400, detail="Inactive user")
    return user

def require_admin(user: Annotated[users.User, Depends(get_current_user)]):
    if user.usertype != "admin":
        raise HTTPException(status_code=403, detail="Admin privileges required")
    return user


def enforce_access(user: users.User, resource: str):
    """
    Reject the request if the user may not access a task or the upload endpoint.

    :param user: The current user.
    :param resource: A task name or 'upload'.
    """
    if not user.canAccess(resource):
        raise HTTPException(status_code=403, detail=f"Access to '{resource}' is not allowed")

# Serve static files (CSS, JS, etc.)
app.mount("/static", StaticFiles(directory="src/static"), name="static")

# Set up templates directory
templates = Jinja2Templates(directory="src/templates")

# Default limits; each user can override these in their account `rateLimit` field.
DEFAULT_RATE_LIMIT: Dict[str, Dict[str, int]] = {
    "default": {"requests": 180, "seconds": 60},
    "/tasks/run": {"requests": 30, "seconds": 60},
    "/tasks/run/{task_id}": {"requests": 120, "seconds": 60},
    "/token": {"requests": 15, "seconds": 60},
}
_rate_limit_hits = defaultdict(deque)


def _resolve_route_path(request: Request) -> str:
    route = request.scope.get("route")
    if route and hasattr(route, "path"):
        return route.path
    return request.url.path


def _get_limit_config(user_rate_limit: Dict[str, Dict[str, int]], route_path: str) -> Dict[str, int]:
    merged = dict(DEFAULT_RATE_LIMIT)
    merged.update(user_rate_limit or {})
    return merged.get(route_path, merged["default"])


def _build_rate_limit_headers(requests_limit: int, remaining: int, reset: int) -> Dict[str, str]:
    return {
        "X-RateLimit-Limit": str(requests_limit),
        "X-RateLimit-Remaining": str(remaining),
        "X-RateLimit-Reset": str(reset),
        "RateLimit-Limit": str(requests_limit),
        "RateLimit-Remaining": str(remaining),
        "RateLimit-Reset": str(reset),
    }


def _check_rate_limit(bucket: str, requests_limit: int, seconds: int) -> Tuple[bool, Optional[int], int, int]:
    now = time.monotonic()
    cutoff = now - seconds
    hits = _rate_limit_hits[bucket]

    while hits and hits[0] <= cutoff:
        hits.popleft()

    if len(hits) >= requests_limit:
        retry_after = max(1, int(seconds - (now - hits[0])))
        return False, retry_after, 0, retry_after

    hits.append(now)
    remaining = max(0, requests_limit - len(hits))
    reset = max(1, int(seconds - (now - hits[0])))
    return True, None, remaining, reset


def _enforce_bucket_limit(bucket: str, route_path: str, user_rate_limit: Dict[str, Dict[str, int]]) -> Dict[str, str]:
    limit = _get_limit_config(user_rate_limit, route_path)
    try:
        requests_limit = int(limit.get("requests", 0))
        seconds = int(limit.get("seconds", 60))
    except (TypeError, ValueError):
        raise HTTPException(
            status_code=500,
            detail="Invalid rate limit configuration"
        )

    if (seconds <= 0) and (requests_limit > 0):
        return {}

    if requests_limit <= 0:
        raise HTTPException(
            status_code=403,
            detail="You are not authorized to access this route"
        )

    is_allowed, retry_after, remaining, reset = _check_rate_limit(bucket, requests_limit, seconds)
    headers = _build_rate_limit_headers(requests_limit, remaining, reset)
    if not is_allowed and retry_after is not None:
        headers["Retry-After"] = str(retry_after)
        raise HTTPException(
            status_code=429,
            detail="Rate limit exceeded",
            headers=headers
        )
    return headers


async def enforce_user_rate_limit(
    request: Request,
    response: Response,
    user: Annotated[users.User, Depends(get_current_user)]
):
    route_path = _resolve_route_path(request)
    bucket = f"{user.username}:{route_path}"
    headers = _enforce_bucket_limit(bucket, route_path, user.rateLimit)
    response.headers.update(headers)

# Custom Exception Handler for HTTPException
@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException):
    """Renders an HTML error page instead of JSON response for HTTP exceptions."""

    if request.url.path == "/login":
        return RedirectResponse(url="/login?success=0", status_code=303)

    return templates.TemplateResponse(
        "error.html",
        {"request": request, "exc": exc, "title": "Databoard"},
        status_code=exc.status_code,
        headers=exc.headers
    )

@app.get("/login", response_class=HTMLResponse, include_in_schema=False)
async def login_form(request: Request, success: str = Query(False)):
    """Serves a simple HTML login form."""
    template_name = "success.html" if success == "1" else "login.html"
    return templates.TemplateResponse(template_name, {"request": request, "success": success, "title": "Databoard"})

@app.post("/login", include_in_schema=False)
async def login(form_data: Annotated[OAuth2PasswordRequestForm, Depends()]):
    """Handles login and redirects with token in the hash fragment."""
    access_token = accounts.getAccessToken(form_data)
    redirect_url = f"/login?success=1#access_token={access_token.access_token}"
    return RedirectResponse(url=redirect_url, status_code=303)

@app.get("/", include_in_schema=False)
async def homepage(request: Request):
    # try:
    #     taskcount = await worker.getQueueLength()
    # except Exception as e:
    #     taskcount = None
    taskcount = None
    return templates.TemplateResponse("home.html", {"request": request, "title": "Databoard", "taskcount" : taskcount})

@app.get("/tasks")
async def tasks_list(user: Annotated[users.User, Depends(get_current_user)]):
    """List the available task types."""
    return {"tasks": list(TASKS.keys())}

@app.get("/tasks/get")
async def task_models(
    user: Annotated[users.User, Depends(get_current_user)],
    task: str = Query(..., description="The task name"),
):
    """
    List the available models for a task.

    Only users that have the task in their scope may list its models.
    """
    enforce_access(user, task)

    taskObj = TASKS.get(task)
    if taskObj is None:
        raise HTTPException(status_code=400, detail=f"Unsupported task type '{task}'")

    return {"task": task, "models": taskObj.getModels() or []}

@app.post("/tasks/run")
async def task_add(
        user: Annotated[users.User, Depends(get_current_user)],
        _rate_limit: Annotated[None, Depends(enforce_user_rate_limit)],
        request: Request,
        payload: payloads.TaskInput,
        wait: conint(ge=0, le=10) = 0
):
    """
    Generate a task

    Post a JSON document with the following keys to create a task:

    - task: The task type, one of 'summarize', 'coding', 'annotate', 'triples', 'parse' or 'detect'.
    - input: The input text as a string or a list of strings.
    - options: Additional configuration (optional).
    - format: The result format, 'batch' (default) or 'entries'.

    The summarize task understands the following options keys:

    - rules: For the multi summarize mode, the codebook with selection rules.
             An array of dicts with the keys category, description, and optionally example.
             Each description should prompt the selection of specific text passages that will be summarized.
             The workflow can be used for open coding tasks.
    - mode: 'single' to output a single value (default),
            'multi' to output a value for each category.

    The coding task understands the following options keys:

    - rules: The codebook, an array of dicts with the keys category, description, and example
    - mode: 'single' to decide for one category for each case (default),
            'multi' to output a decision for each category.

    The annotate tasks needs a rule book in the options:

    - rules An array of dicts with the keys category, description, and example.
            The description is used to identify text segments.
            The example should contain comma separated text segments that match the rule.
            The category will be used as value attribute in the annotation.

    The parse task requires a model that identifies the parser to use:

    - model: The task parses the input texts and returns XML using a parser generated by DHParser.
             The model must identify a supported parser or the request is rejected with status 400.
             Currently, only 'dio' is supported as a model.

    The detect task runs image detection with a model such as YOLO:

    - model: The detection model, defaults to 'lucia'.
             The model file must be available on the server or the request is rejected with status 400.
    - conf: The confidence threshold for detections (default 0.25).
    - iou: The non-maximum-suppression IoU threshold (default 0.45).
    - maskConf: The confidence threshold for mask pixels; pixels below it are
                excluded when the polygon is traced (default 0.5).
    - simplify: How much the polygon outline is simplified, as a fraction of its
                perimeter (default 0.005; 0 disables simplification).
    The input are file references as returned by the /upload endpoint (for example
    "file:batch/uuid.jpg"), or inline images as data URIs (for example "data:image/jpeg;base64,...").
    Inline images are stored in the shared data folder; only references are passed to the worker,
    so no image bytes enter the task queue. The result is the detected shapes (bbox, score, label
    and polygon).

    The following options are supported for all LLM task types:

    - model: The model to use, overrides the server default.
             Candidates are: 'Llama-3.3-70B' (default), 'mistral-small',
                             'gemma-3-27b-it', 'gemma-3',
                             'gpt-oss-120b', 'Apertus-8B-Instruct-2509'.
    - temperature: The temperature to use (overrides the server default which is NOT_GIVEN).
    - raw: If true, returns the raw LLM output and by passes all task post-processing (default: false).

    All LLM task types support custom prompts:

    In the options, you can optionally define a custom prompt template name in the `prompts` key.
    The  prompt template files matching the name must be available on the server.
    Alternatively, provide an object with the prompt text in the `user` and `system` values.
    The templates support the following keys in double curly bracket placeholders

    - `{{text}}`: Will be replaced by the input value.
    - `{{rules}}`: Will be replaced by the prepared codebook, annotation or summary rules.
                   The databoard automatically prepares a markdown text representation of the rules.

   Example for a coding task:
    ```
    {
      "task": "coding",
      "input": ["How is it going?", "Hello", "Sure!"],

      "options": {
          "rules": [
              {"category":"A","description":"A question", "example":"Why?"},
              {"category":"B","description":"An answer", "example":"Yes!"}
          ],
          "mode": "multi"
      }
    }
    ```

    After posting a task, use the tasks/run/{taks_id} endpoint to get status
    updates and the result.

    Optionally, for quick tasks, set the query parameter `wait` to a number of seconds.
    When creating the task, it will directly check the result for this timespan and,
    if possible, return the result with the response.

    If you want to use a custom external LLM server such as Blabador,
    pass server URL and access token in the options. All OpenAI compatible servers are supported.
    The access token travels with the task through the queue broker to the worker and is only
    held in the worker's memory for the duration of the task. It is not written to disk and is
    overwritten when the next task with different server options is processed.
    Furthermore, also make sure to pass a valid model name that is supported by the LLM server.

    Example:
    ```
    {
      "task": "summarize",
      "input": ["This is a long text to summarize."],

      "options": {
          "model": "alias-apertus",
          "server": {
            "url": "https://api.blablador.fz-juelich.de/v1/",
            "accesstoken": "YOURACCESSTOKEN"
          }
      }
    }
   ```

    The format key (also available as the `format` query parameter on the status
    endpoint) selects the shape of the result:
    - 'batch' (default): The answers are returned under an 'answers' key, one
      result per input, for both single tasks and batches of tasks.
    - 'entries': One entry per input with its own state, including the entries
      already finished while the batch is still pending.

    The parse and detect tasks split the input into one task per input. The
    overall state is PENDING while any input is pending, then SUCCESS,
    MIXED (some inputs failed) or FAILURE (all inputs failed).

    :param user:
    :param request:
    :param payload:
    :param wait Maximum seconds to wait for the task to be finished.
    :return:
    """

    # TODO: put user.username in the task data

    enforce_access(user, payload.task)

    try:
        task = TASKS.get(payload.task)
        if task is None:
            raise worker.InvalidRequest(f"Unsupported task type '{payload.task}'")

        # Image tasks accept inline images (data URIs) in the input. Store them
        # in the data folder and pass references, so no image bytes enter the queue.
        if getattr(task, 'materializeImages', False):
            try:
                payload.input = fileio.materializeImages(payload.input)
            except ValueError as error:
                raise worker.InvalidRequest(str(error)) from error

        submitted = worker.submit(task, payload.input, payload.options, tier=user.tier)
        result = await worker.getStatus(submitted.id, wait, fmt=payload.format)
        return results.to_response(result, submitted.id)

    except worker.InvalidRequest as e:
        return results.to_error_response(str(e), 400)
    except ValueError as e:
        result = {"state": "FAILURE", "msg": str(e)}
    except Exception:
        # Don't show messages for unexpected errors, but log the full
        # traceback so the failure is visible in the app container logs.
        logger.exception("Failed to process task '%s'", payload.task)
        result = {"state": "FAILURE"}

    return results.to_response(result)


@app.post("/upload")
async def upload_files(
    user: Annotated[users.User, Depends(get_current_user)],
    _rate_limit: Annotated[None, Depends(enforce_user_rate_limit)],
    files: List[UploadFile] = File(...)
):
    """
    Upload image files for later processing.

    The files are stored in a fresh folder of the shared input data folder and
    their references are returned. Pass those references as the input of a
    'detect' task. The images are not put into the task queue.

    :param user:
    :param files: One or more image files.
    :return: A JSON document with the list of stored references.
    """
    enforce_access(user, "upload")
    return {"files": await fileio.saveUploads(files)}


@app.get("/tasks/run/{task_id}")
async def task_get(
    user: Annotated[users.User, Depends(get_current_user)],
    _rate_limit: Annotated[None, Depends(enforce_user_rate_limit)],
    task_id: str,
    wait: conint(ge=0, le=10) = 0,
    format: str = "batch"
):
    """
    Get the task status and if finished the result

    :param user:
    :param task_id:
    :param wait Maximum seconds to wait for the task to be finished.
    :param format The result format, 'batch' (default) or 'entries'.
    :return:
    """
    # TODO: Check user.username in the task data
    try:
        result = await worker.getStatus(task_id, wait, fmt=format)
        return results.to_response(result, task_id)
    except Exception as e:
        logger.exception("Failed to get status for task '%s'", task_id)
        result = {"state":"FAILURE", "msg": str(e)}
        return results.to_response(result)

@app.get("/tasks/count")
async def task_count(
    _rate_limit: Annotated[None, Depends(enforce_user_rate_limit)],
    admin: Annotated[users.User, Depends(require_admin)]
):
    """
    Get the number of tasks in the queue

    :param user:
    :param task_id:
    :param wait Maximum seconds to wait for the task to be finished.
    :return:
    """


    taskcount = await worker.getQueueLength()

    response = Response(
        content=json.dumps({"total": taskcount}),
        status_code=200,
        media_type="application/json"
    )
    return response


@app.post("/token")
async def token(response: Response, form_data: Annotated[OAuth2PasswordRequestForm, Depends()]) -> users.Token:
    """
    Login endpoint to get an access token
    (for use in the Swagger UI)

    :param form_data:
    :return:
    """
    account = accounts.accounts.get(form_data.username, {})
    route_path = "/token"
    bucket = f"token:{form_data.username}:{route_path}"
    headers = _enforce_bucket_limit(bucket, route_path, account.get("rateLimit", {}))
    response.headers.update(headers)
    return accounts.getAccessToken(form_data)

@app.get("/users", response_model=List[users.PublicUser])
async def users_list(
    _rate_limit: Annotated[None, Depends(enforce_user_rate_limit)],
    admin: Annotated[users.User, Depends(require_admin)]
):
    """
    List all users (admin permissions required).
    """
    return [users.PublicUser(**u) for u in accounts.accounts.values()]


@app.post("/users/add", response_model=users.PublicUser)
async def users_add(
    _rate_limit: Annotated[None, Depends(enforce_user_rate_limit)],
    admin: Annotated[users.User, Depends(require_admin)],
    username: str = Body(...),
    password: str = Body(...),
    email: Optional[str] = Body(None),
    fullname: Optional[str] = Body(None),
    usertype: str = Body("human"),
    tokenExpires: bool = Body(True),
    rateLimit: Optional[Dict[str, Dict[str, int]]] = Body(None),
    scopes: Optional[List[str]] = Body(None),
    tier: str = Body("common")
):
    """
    Add a user (admin permissions required).

    :param admin:
    :param username:
    :param password:
    :param email:
    :param fullname:
    :param usertype:
    :param tokenExpires:
    :param scopes: The task names and 'upload' the user may access,
                   or None for no access.
    :param tier: The queue tier, 'common' or 'priority'.
    :return:
    """
    return accounts.addUser(
        username=username,
        password=password,
        email=email,
        fullname=fullname,
        usertype=usertype,
        tokenExpires=tokenExpires,
        rateLimit=rateLimit,
        scopes=scopes,
        tier=tier
    )


@app.patch("/users/tier/{username}", response_model=users.PublicUser)
async def users_patch_tier(
    username: str,
    _rate_limit: Annotated[None, Depends(enforce_user_rate_limit)],
    admin: Annotated[users.User, Depends(require_admin)],
    tier: str = Body(...)
):
    """
    Set the queue tier of a user (admin permissions required).

    :param username:
    :param tier: The queue tier, 'common' or 'priority'.
    :return:
    """
    return accounts.setTier(username, tier)


@app.patch("/users/scopes/{username}", response_model=users.PublicUser)
async def users_patch_scopes(
    username: str,
    _rate_limit: Annotated[None, Depends(enforce_user_rate_limit)],
    admin: Annotated[users.User, Depends(require_admin)],
    scopes: Optional[List[str]] = Body(...)
):
    """
    Grant or restrict the tasks a user may access (admin permissions required).

    The scopes are the task names and 'upload' the user may use. Pass an empty
    list or null to deny everything.

    :param username:
    :param scopes: A list of task names and 'upload', or None.
    :return:
    """
    return accounts.setScopes(username, scopes)

@app.post("/users/disable/{username}", response_model=users.PublicUser)
async def users_disable(
    username: str,
    _rate_limit: Annotated[None, Depends(enforce_user_rate_limit)],
    admin: Annotated[users.User, Depends(require_admin)]
):
    """
    Disable a user account  (admin permissions required).
    :param username:
    :param admin:
    :return:
    """
    return accounts.disableUser(username)

@app.delete("/users/delete/{username}")
async def users_delete(
    username: str,
    _rate_limit: Annotated[None, Depends(enforce_user_rate_limit)],
    admin: Annotated[users.User, Depends(require_admin)]
):
    """
    Delete a user account  (admin permissions required).
    """
    return accounts.deleteUser(username)


@app.patch("/users/patch/{username}", response_model=users.PublicUser)
async def users_patch_rate_limit(
    username: str,
    _rate_limit: Annotated[None, Depends(enforce_user_rate_limit)],
    admin: Annotated[users.User, Depends(require_admin)],
    rateLimit: Dict[str, Dict[str, int]] = Body(...)
):
    """
    Update rate limit configuration for a user (admin permissions required).

    Pass the new rate limit configuration as JSON in the request body.
    Example:
    {
      "rateLimit": {
        "/tasks/run": {"requests": 10, "seconds": 60},
        "/tasks/run/{task_id}": {"requests": 100, "seconds": 60}
      }
    }

    Disable the rate limit for a route by setting seconds to 0.
    Disable access to a route by setting requests to 0.

    :param username:
    :param admin:
    :param rateLimit:
    :return:
    """
    if username not in accounts.accounts:
        raise HTTPException(status_code=404, detail="User not found")

    user = accounts.accounts[username]
    user["rateLimit"] = rateLimit
    accounts.saveUsers()
    return users.PublicUser(**user)


# @app.get("/hash/{secret}")
# async def get_hash(secret):
#     return accounts.hashPassword(secret)
