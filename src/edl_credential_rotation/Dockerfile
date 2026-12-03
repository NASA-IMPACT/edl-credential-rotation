ARG PYTHON_VERSION=3.12

FROM public.ecr.aws/lambda/python:${PYTHON_VERSION} AS builder

ARG EARTHACCESS_AUTH_VERSION
RUN pip install "earthaccess-auth==${EARTHACCESS_AUTH_VERSION}" --target "/asset"

FROM public.ecr.aws/lambda/python:${PYTHON_VERSION}

COPY --from=builder /asset /asset
COPY ./handlers/ /asset/app

RUN ls -l /asset/app
