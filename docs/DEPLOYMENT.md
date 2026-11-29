# Deployment Guide

How the Anchorage GIS MCP server is deployed to AWS Lambda. Day-to-day
operations (kill switch, throttles, alarms) are in [RUNBOOK.md](RUNBOOK.md).

## Prerequisites

- AWS account, AWS CLI configured
- Terraform >= 1.0
- Python 3.14 and `uv`

## Deploy

There is one stack, prod, in Terraform workspace `anchorage-gis-prod`.

```bash
# Commit first: the script refuses a working tree with uncommitted changes.
./scripts/deploy.sh -e prod
python scripts/smoke_prod.py
```

`deploy.sh` validates `config.yaml`, packages the Lambda from `uv.lock`,
selects the workspace, passes `prod.tfvars` and runs Terraform. It asks
for confirmation before applying.

A bare `terraform plan` without `-var-file=prod.tfvars` stops on the
missing `lambda_name` / `stage_name` instead of planning against other
names. `terraform/aws/config.yaml` is a build artifact that `deploy.sh`
copies from the repo root, so a plan run without the script reads a stale
copy.

First-time setup of the S3 state backend is in
[terraform/bootstrap/README.md](../terraform/bootstrap/README.md).

## Endpoints

| Endpoint | Auth | Use |
|----------|------|-----|
| `https://anchorage-gis.codeforanchorage.org/mcp` | none; stage throttle + fleet WAF | Public |
| `/mcp-gcc` on the same host | API key | M365 GCC Copilot connector |

```bash
cd terraform/aws
terraform output -raw api_gateway_url
```

No Lambda Function URL is created. Requests over the stage throttle get
a 429; API Gateway ends any request at 29 seconds.

## Configuration

`config.yaml` ships inside the Lambda zip and is read at runtime. The
`OPENCONTEXT_CONFIG` environment variable is left empty, because Lambda
caps environment variables at 4 KB.

Two sizing values are read from `config.yaml` in preference to
`prod.tfvars`:

```yaml
aws:
  lambda_memory: 1024
  lambda_timeout: 28   # must stay under the gateway's 29 seconds
```

`lambda_name` works the other way round: `prod.tfvars` wins. Throttle,
concurrency and alarm settings are in `prod.tfvars`.

## Monitoring

- **CloudWatch Logs:** `/aws/lambda/anchorage-gis-mcp-prod`
- **Tail logs:** `aws logs tail /aws/lambda/anchorage-gis-mcp-prod --follow`
  (in Git Bash on Windows, prefix with `MSYS_NO_PATHCONV=1`)

## Destroy

This removes the live service. Check the workspace first, and pass
the var-file so the plan names the resources that actually exist:

```bash
cd terraform/aws
terraform workspace show        # must print anchorage-gis-prod
terraform destroy -var-file=prod.tfvars
```

## Troubleshooting

| Issue | Solution |
|-------|----------|
| Multiple plugins | Enable only ONE in `config.yaml` |
| 504 from the gateway | A call ran past 29 seconds; narrow the query |
| 500 error | Check CloudWatch logs, validate config |
| Deploy refuses to run | Commit or stash the working tree |
