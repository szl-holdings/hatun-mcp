# PostgreSQL Khipu handoff

The optional PostgreSQL backend serializes Hatun receipt appends on one admitted application session. Both origins must connect to the same authoritative writable database through direct or session-pooled connections. Transaction pooling cannot preserve the writer lock. Use dedicated unprivileged login roles per origin, a separately held database-owner credential, TLS with identity verification for connections between hosts, synchronous local commits, durable storage, and an independently exercised backup and recovery policy. Database failover needs its own tested fencing and replication guarantees.

## First migration

1. Identify the deployed revision, the current writer and its signer trust root. Stop accepting receipt-producing requests and drain in-flight operations while retaining the original process. The legacy chain lives in that process. An ordinary restart loses access to it. Recover the full ordered receipt objects through the owner's authorized export procedure, including envelopes and every field. The recent resource retains at most 20 entries and the legacy hosted HTTP allowlist excludes it. A public zero-depth response describes just the observed process and requires the owner to establish continuity with earlier process lifetimes.
2. Save the full export as UTF-8 JSON Lines in a private location. Independently pin a checkpoint document before import. Include `origin` (owner's instance identifier), `source_revision` (40 lowercase hex digits), `captured_at` (timestamp with timezone), `depth`, `head`, and `export_sha256` (digest of the exact export bytes). Retain the checkpoint's SHA-256 through a separately trusted channel. A verified empty origin uses a zero-byte export, the zero-depth genesis head and the digest of zero bytes. Verify signatures against the admitted public trust root under the applicable historical policy. The importer verifies full-envelope preservation and existing Hatun hash linkage. Signer trust and origin authorization come from the owner.
3. Prepare a dedicated database and pre-existing, separately provisioned login roles. The selected runtime role must have no elevated privileges or inherited administrative roles. Use a dedicated database with no broad default grants. Through the operator environment, bind `HATUN_KHIPU_ADMIN_DSN` and invoke `python -m hatun_mcp.khipu_admin restore --file <private-export> --checkpoint <private-checkpoint> --checkpoint-sha256 <independent-digest> --writer <first-login>`. Receipt validation, schema creation, the immutable bootstrap checkpoint and role admission commit together. An existing schema or mismatch aborts the operation. Keep any observed production evidence out of Git.
4. Configure each process with `HATUN_KHIPU_MODE=postgres`, its own protected `HATUN_KHIPU_DSN` and its admitted `HATUN_KHIPU_EPOCH`. The first admission is epoch 1. A missing or partial durable configuration fails at startup. A legacy process with none of these settings still uses process memory. Keep database-owner credentials out of application processes. Use one application worker per writer and never fork a live session.
5. Validate the source revision, writer identity, auth and signer admission through approved read-only checks. Require `/readyz` to report `receipt_storage=POSTGRESQL` and `receipt_chain=VERIFIED`; the standby must refuse receipt-producing calls and report unready. Verify the durable head/depth and a source-bound governed receipt with the selected owner-approved staging fixture. A standby that cannot acquire authority cannot start a governed backend call.

## Check the public storage report

Use the [public runtime witness](LIVE_HATUN_PUBLIC_RUNTIME_WITNESS.md) on the
approved public origin. Pass the independently reviewed 40-character source
revision and a new private output path. The command observes the live route
only. Verify a private standby and the writer epoch separately before routing.

```sh
python tools/live_hatun_public_runtime_witness.py --require-postgres \
  --expected-source "$APPROVED_HATUN_SHA" --out "$PRIVATE_WITNESS_PATH"
```

Read the saved report even though the command always returns exit 2 and HOLD.
Require an exact `POSTGRESQL` storage label, a verified chain, HTTP 200 readiness
and matching source. The extra reason `POSTGRES_RECEIPT_STORAGE_NOT_REPORTED`
flags process memory or an unavailable label even if the server reports ready.
A PostgreSQL label can appear on an unready server. A public observation cannot
verify writer ownership, persistence, receipt continuity or signer trust, and
never authorizes promotion. Without the flag the generic report is unchanged.

## Handoff and rollback

1. Gate new work at the admitted origin and drain running requests. Close the source writer through the owner's service procedure. The database refuses a handoff while the old session or a governed request retains its lock.
2. Obtain an independently recorded final checkpoint and old epoch. Run `python -m hatun_mcp.khipu_admin promote --from-writer <old-login> --to-writer <new-login> --epoch <old-epoch> --depth <final-depth> --head <final-head>` under owner credentials. Promotion validates the whole history, revokes old access, grants the new role and increments the epoch in one transaction.
3. Activate the exact admitted build using the new login and incremented epoch. Verify the first new receipt links to the captured head, that complete prior receipts are still present and that the old writer is refused. Route only after the separate operational proofs. To roll back, repeat the same procedure in reverse with the **current** head, depth and epoch. Each handoff advances the epoch; restoring an earlier database or epoch would discard acknowledged work.
4. If a commit or network acknowledgement is uncertain, the process stops admitting writes. Freeze ingress and reconcile the database-backed history and downstream operation evidence before resubmission. External tool side effects and client delivery do not participate in the receipt database transaction. Keep explicit downstream idempotency/reconciliation for state-changing operations. Full history is rechecked on admission/append; measure latency and capacity with representative history lengths before production use.

## Isolated tests

Set `HATUN_TEST_PG_DSN` only for a disposable standalone test cluster. The test harness creates uniquely named databases and two roles per scenario and cleans them up after the test. Run `python -m pytest -q tests/test_khipu_postgres.py`. The CI workflow starts a private Unix-socket-only PostgreSQL instance for these tests.

The crash test restores 31 synthetic signed receipts. Its disposable child
acknowledges receipt 32 and exits without closing the writer session. The
test promotes a second login, checks that the old login cannot append,
and verifies the linked 33rd receipt after reopening the store. It checks
every signature with an independently retained ephemeral public key and
rejects a corrupted signature in a copy. That test keeps PostgreSQL online.

A separate hosted test starts a fresh PostgreSQL instance with a private
Unix socket and no network listener. After the writer exits, it takes a
physical backup with streamed WAL, stops the source, verifies a separate
copy using `pg_verifybackup` and starts the recovered instance. It compares
all signed receipts against the acknowledged history and rejects a stale
checkpoint before promotion. Both clusters run sequentially on one runner.
This covers recovery from a backup taken after the final acknowledgement.
The synchronous drill below covers writes made after a backup.

## Synchronous physical standby

Use `HATUN_KHIPU_MODE=postgres-replicated` for the two-database path.
Keep the primary DSN and epoch above. Supply `HATUN_KHIPU_REPLICA_DSN`
for a direct connection to the admitted physical standby using the same
application role and database. Pin the endpoints independently with verified
TLS, restrict replication access to the designated host, and give the hosts
independent storage and failure domains. Require fsync on both hosts and
exactly `synchronous_standby_names = 'hatun_sync'` on the primary, with
the designated WAL receiver using that application name. Never reuse it
for another receiver. Verify the streaming peer identity and sync state in
the operator deployment. A role name and a matching checkpoint alone do
not establish the identity of a host.

The writer requests remote_apply. It checks replay before backend admission
and before appending. After committing it checks the signed envelope bytes,
checkpoint, ordered history, writer and epoch on the standby before returning.
Loss of confirmation fences that writer even if the local commit succeeded.
Reconcile any uncertain append before restarting. The ordinary postgres
mode only requires one database. For this release require the readiness
check `receipt_replication_required=true` in addition to the checks above.
Verify full-history read latency against the readiness timeout at real scale.

Fencing a database host is a separate operator action. Isolate the former
primary from writes and ingress and establish that it cannot restart as
primary. Verify the acknowledged tip on the survivor before promotion.
Establish a new synchronous standby before admitting the next writer.
Reconcile the final checkpoint, rotate the writer and advance the epoch as
above. Never automatically promote based on loss of connectivity.

The isolated CI drill starts a private streaming pair with 31 signed rows,
rejects a loopback primary and paused replay, then acknowledges eight more
receipts. It immediately stops the primary without a checkpoint and promotes
the survivor. A third cluster restores synchronous protection before the new
writer appends. The drill checks all 40 signatures after reopening and
injects a mismatched confirmation for receipt 41 to check refusal and
fencing. All three disposable data directories share a single hosted runner.
Cross-host fencing and the real production archive still need independent
operational evidence.
