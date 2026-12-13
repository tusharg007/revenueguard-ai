# Recovery integration checks

Run from the project root with the project Python environment active. Use only
dedicated disposable containers. The test creates a database per run and uses
an empty Redis database. It ignores configured service URLs. Run sequentially.
The loopback ports below must be free. PostgreSQL trusts local connections
for this temporary fixture. Use an isolated machine or CI runner.

```sh
docker run --rm -d --name rg-test-db --tmpfs /var/lib/postgresql/data:size=180m -p 127.0.0.1:55182:5432 -e POSTGRES_HOST_AUTH_METHOD=trust -e POSTGRES_DB=rg_test postgres:17-alpine
docker run --rm -d --name rg-test-cache --tmpfs /data:size=16m -p 127.0.0.1:16382:6379 redis:7-alpine redis-server --appendonly no
docker exec rg-test-db pg_isready -U postgres -d rg_test
python -c "import runpy; runpy.run_path('tests/integration_stack.py',run_name='__main__')" --fresh
python -c "import runpy; runpy.run_path('tests/integration_stack.py',run_name='__main__')" --upgrade
```

Wait for the readiness check to succeed before running Python. Stop both
temporary containers after testing, including after an assertion failure.

```sh
docker stop rg-test-db rg-test-cache
```

The upgrade scenario loads the legacy SQL bootstrap, seeds linked records
and runs the upgrade twice. Back up existing databases and pause API writes
and workers before migration. The UUID conversion locks and rewrites legacy
tables. ORM-created string IDs bypass this conversion.

Both scenarios send locally signed fixtures through FastAPI. They exercise
Redis delivery, competing approvals, duplicate payment notifications,
isolated outage signals, circuit recovery, lease expiry, worker restart,
ML scoring and retry exhaustion. Three missing-case warnings are expected.
No provider checkout or external webhook delivery is exercised. The CI
integration job runs the same checks inside the Docker image without publishing it.
