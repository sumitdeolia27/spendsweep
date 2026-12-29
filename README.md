# SpendSweep

Finds AWS resources that cost money and do nothing, prices them, and fixes them only after you
approve. [SPEC.md](SPEC.md) describes everything in detail.

## Try it on a mock AWS

It costs nothing and never touches real AWS.

```bash
bash scripts/install-node.sh   # once, if you have no Node: it builds the dashboard
make setup    # once: install the locked packages and build the dashboard
make demo     # plant waste in a mock AWS and scan it
make dashboard   # the same in the browser, at http://127.0.0.1:8787
```

The dashboard shows the last scan: the total, the trend, and the evidence for each problem. It can
also start a new scan, which only reads from AWS, and it lists earlier fixes with their undo
commands. Its fix button runs the same safety checks as `spendsweep fix`, shows the plan first, and
then asks you to type the resource ID. Only your own computer can open it.

## In Docker

```bash
make image        # build the image
make image-test   # scan the mock with it, on a read-only file system
make image-scan   # look for known security holes that have a fix
```

The image is 309 MB on disk (79 MB compressed), runs as user 10001 and writes only to `/data`,
where the database lives.

## In Kubernetes

Needs Docker, [kind](https://kind.sigs.k8s.io/), kubectl and jq. On Ubuntu,
`bash scripts/install-kind.sh` installs all but Docker.

```bash
make kind-up      # a small cluster on this machine, with a scan every night at 02:00
make kind-demo    # plant fresh waste and scan it now
make kind-test    # check a second scan and a failed scan
make kind-down    # delete the cluster and its data
```

The cluster scans the mock only. Its nightly scan runs only while the computer and Docker are on.

## On GitHub

Every pull request and every push to `main` runs the code checks, builds and scans the image, and
runs a scan in a fresh Kubernetes cluster ([ci.yml](.github/workflows/ci.yml)). A tag such as
`v0.1.0` runs the same checks, then publishes the image to the GitHub Container Registry with a
list of everything inside it ([release.yml](.github/workflows/release.yml)). GitHub holds no AWS
keys. It can also [scan a real account every night](docs/nightly.md) and send a short message.
