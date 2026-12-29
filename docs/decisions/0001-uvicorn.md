# uvicorn and httpx2 as dependencies

FastAPI only describes the pages. It needs a server program to answer the browser, and uvicorn is
the small one that FastAPI's own documentation uses. We start it on 127.0.0.1 only.

httpx2 is for the tests alone: FastAPI's test client needs it. It is not in the Docker image.

Forms are read with Python's own `parse_qsl`, so python-multipart is not needed.
