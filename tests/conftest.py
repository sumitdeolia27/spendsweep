import os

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
