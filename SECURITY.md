# Security policy

Report suspected vulnerabilities privately to the maintainers; do not open a public issue
before a fix is available.

## Scope

The library guards the ORM boundary (queryset writes, direct state-row writes, partial rows,
unsupported write arguments, and time-travel context mismatches). It is **not** a
cryptographic tamper-evidence layer: raw SQL and database superuser access can rewrite
history. Protect the database with grants, backups, and network policy when adversarial
database access is in scope.

`user` and `http_request_id` are recorded audit metadata; the library does not authenticate
or authorize them. Pass the authenticated principal yourself.
