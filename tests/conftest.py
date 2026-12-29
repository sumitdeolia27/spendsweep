import functools
import os

import botocore.session
from botocore.loaders import create_loader

# Before anything imports moto: no built-in images, and never real credentials.
os.environ["MOTO_EC2_LOAD_DEFAULT_AMIS"] = "false"
os.environ.update(
    AWS_ACCESS_KEY_ID="testing",
    AWS_SECRET_ACCESS_KEY="testing",
    AWS_SESSION_TOKEN="testing",
    AWS_EC2_METADATA_DISABLED="true",
)
for name in ("AWS_PROFILE", "AWS_ENDPOINT_URL", "SPENDSWEEP_CONFIG", "SPENDSWEEP_DB"):
    os.environ.pop(name, None)

# moto starts a new AWS session for every test, and each session searches and reads botocore's
# service descriptions again. That takes seconds on a Windows drive. They never change, so all
# sessions share one loader. Each test still has its own mock account.
vars(botocore.session)["create_loader"] = functools.cache(create_loader)
