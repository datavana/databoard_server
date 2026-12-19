# Databoard Server

The repository contains the server component of the Databoard Service.

See the meta repository https://github.com/datavana/databoard for on overview of the components.

## Getting started locally

1. Configure the environment:  
   If you want to work with UniGPT or another LLM server, 
   copy the `.env.default` file to `.env` and 
   provide the LLM server URL and access token in this file.

   The server imports the databoard core package.
   Therefore, it is important to follow the databoard folder structure as described in 
   the databoard meta package. The server containers use the parent folder
   as build context and import the databoard_core package from the folder. 
   Alternatively, adjust the Dockerfiles. 

   Create a root user account by following the instructions
   in `examples/setupusers.py`.

2. Fire up the containers:  
   ```
   docker compose up -d
   ```
3. Open http://localhost:8000

For trouble shooting, see the logs of the containers.

## Ollama containers

 
If you want to use Ollama, start the container
(alternatively, set the replica count of ollama to 1 in the docker-compose.yml):

```
docker compose up -d --scale ollama=1
```

Install a model:
```
docker exec -it db_ollama ollama pull llama3.2
```

In addition to the Ollama API, you can start the Ollama Web UI:
```
docker compose up -d --scale webui=1
```

Ollama Web UI:  http://localhost:8282/  
Ollama API: http://localhost:11434/

## Qdrant container

The repository also contains a Qdrant container:
```
docker compose up -d --scale qdrant=1
```

You will find the Qdrant dashboard on http://localhost:6333/dashboard
Examples for importing data into Qdrant can be found in the databoard_core repository.


## The application

### Components

The databoard frontend is implemented using FastAPI,
see `src/app.py` for the implementation. The frontend

The frontend creates jobs using Celery. 
Worker processes running in a dedicated celery container
are responsible for processing the jobs.
See `src/jobs/worker.py` for the implementation. 

Celery is configured to use the rabbitmq service 
as message broker and the file system (see the data/.jobs folder) as task backend.

### Folder structure

- src: The main application folder for the API and the web interface.
- container: Docker files for the containers of the server app.
- examples: Contains examples how to use the databoard server.
- data: Folder used by the server to store job input, output and other temporary data.
  Make sure to ignore the data in .gitignore. 


- src/jobs: Implementation of the job system.
- src/static: Static assets for the web interface.
- src/templates: Templates for the web interface
- src/users: User management classes.

## User management

User accounts are managed with the `/users` endpoints (admin permissions required):

- `GET /users` — list all users.
- `POST /users/add` — create a user.
- `PATCH /users/patch/{username}` — update a user's `tier`, `scopes` or `rateLimit`.
- `POST /users/disable/{username}` — disable a user.
- `DELETE /users/delete/{username}` — delete a user.


All accounts are saved in `data/.users/users.json`. For the initial setup, create a root
user by following the instructions in `examples/setupusers.py`; the root user can then
create and manage other users. Make sure to configure the DATABOARD_SECRET_KEY in the environment variables as it is used for hashing.

### User fields

- `username` — the login name.
- `password` — the password, stored as a bcrypt hash.
- `email`, `fullname` — optional contact information.
- `usertype` — `human`, `bot` or `admin` (default `human`).
- `tokenExpires` — whether access tokens expire (default `true`).
- `rateLimit` — per-route rate limits, for example
  `{"/tasks/run": {"requests": 10, "seconds": 60}}`. Set `seconds` to `0` to disable
  a limit, or `requests` to `0` to deny a route.
- `scopes` — the tasks the user may access, for example
  `["parse", "detect", "upload"]`. Admins can access everything; other users can only
  access their scopes. Empty or `null` denies everything. The available task names are
  `summarize`, `coding`, `triples`, `annotate`, `parse` and `detect`. In addition, the 'upload' scope can be granted.
- `tier` — the queue tier, `common` or `priority` (default `common`).
  Priority users' tasks are routed to the priority queue.

Example account:

```json
{
  "root": {
    "username": "root",
    "fullname": "Root User",
    "email": "",
    "usertype": "admin",
    "password": "HASHEDPASSWORD",
    "tokenVersion": 1,
    "tokenExpires": true,
    "disabled": false,
    "scopes": null,
    "tier": "common"
  }
}
```

# Deployment

The databoard_deploy repository contains the Kubernetes resources
to deploy the databoard service to https://databoard.uni-muenster.de.
