# mcp-bucket-manage

An [MCP](https://modelcontextprotocol.io) server that lets an AI assistant manage **S3 buckets** — both **AWS S3**
and **OpenStack Swift through its S3 API** (credentials created with `openstack ec2 credentials create`).

Work happens in the *current bucket*: create folders, list, read, write, upload, download, copy, move, rename and delete
files and folders. Credentials come from **environment variables**; the server is started with **`uvx` straight from
GitHub / GitLab** — nothing to install or publish.

## Quick start

```bash
export AWS_ACCESS_KEY_ID=...            # for Swift: the `access` value from `openstack ec2 credentials create`
export AWS_SECRET_ACCESS_KEY=...        # for Swift: the `secret` value
export S3_ENDPOINT_URL=https://swift.example.com:8080   # omit for AWS S3
export S3_BUCKET=my-bucket

uvx --from git+https://github.com/barozek90/mcp-bucket-manage mcp-bucket-manage
```

The server speaks MCP over **stdio**, so you normally don't run it by hand — you register that command in your MCP client
(see [Client configuration](#client-configuration)).

### Running from GitHub or GitLab

| Source | Command |
|---|---|
| GitHub (https) | `uvx --from git+https://github.com/barozek90/mcp-bucket-manage mcp-bucket-manage` |
| GitHub (ssh, private repo) | `uvx --from git+ssh://git@github.com/barozek90/mcp-bucket-manage.git mcp-bucket-manage` |
| GitLab (https) | `uvx --from git+https://gitlab.example.com/<group>/mcp-bucket-manage.git mcp-bucket-manage` |
| GitLab (ssh, private / self-hosted) | `uvx --from git+ssh://git@gitlab.example.com/<group>/mcp-bucket-manage.git mcp-bucket-manage` |
| Pinned to a tag / branch / commit | append `@v0.1.0` (or `@main`, `@<sha>`) to the git URL |

* Private repositories: prefer the `ssh` form (uses your SSH key/agent); `https` needs a git credential helper or token.
* `uvx` caches what it built. To pick up new commits use `uvx --refresh --from ...`, or pin a tag and bump it on release.
* `uv` downloads a suitable Python automatically (the server needs Python ≥ 3.10).

## Configuration (environment variables)

| Variable | Required | Meaning |
|---|---|---|
| `AWS_ACCESS_KEY_ID` | yes | Access key (alias: `S3_ACCESS_KEY`). For Swift: `access` from `openstack ec2 credentials create`. |
| `AWS_SECRET_ACCESS_KEY` | yes | Secret key (alias: `S3_SECRET_KEY`). For Swift: `secret`. |
| `AWS_SESSION_TOKEN` | no | Session token for temporary AWS credentials. |
| `S3_ENDPOINT_URL` | Swift: yes | S3 endpoint. Fallbacks: `AWS_ENDPOINT_URL_S3`, `AWS_ENDPOINT_URL`. Unset = AWS S3. |
| `S3_BUCKET` | no | The initial *current bucket*. Can be changed at runtime with `set_current_bucket`. |
| `AWS_DEFAULT_REGION` | no | Region (also `AWS_REGION`, `S3_REGION`). Default `us-east-1`. For Swift it must equal the `location` of the `s3api` middleware (often `us-east-1` or your region name, e.g. `RegionOne`). |
| `S3_ADDRESSING_STYLE` | no | `path`, `virtual` or `auto`. Default: `path` when `S3_ENDPOINT_URL` is set, otherwise `auto`. |
| `S3_CA_BUNDLE` | no | CA bundle for private/internal TLS certificates (fallback `AWS_CA_BUNDLE`). |
| `S3_VERIFY_SSL` | no | `false` disables TLS verification (testing only). |
| `S3_READ_ONLY` | no | `true` disables every tool that modifies the bucket. |
| `S3_LOCAL_ROOT` | no | Restricts local paths used by upload/download tools to this directory. **Recommended** (see [Security](#security)). |
| `S3_MAX_READ_BYTES` | no | Cap for `read_object` (default 1 MiB). |

The server starts even without credentials; tools then answer with a clear "Missing credentials" message, and
`server_info` shows the effective configuration (the secret is never shown).

### OpenStack Swift via the S3 API

1. Make sure the `s3api` middleware (or Ceph RGW's S3 API) is enabled on your cloud — ask your admin if unsure.
2. Create EC2-style credentials for your current project:

   ```bash
   openstack ec2 credentials create
   # +------------+----------------------------------+
   # | access     | 4f1c...                          |   -> AWS_ACCESS_KEY_ID
   # | secret     | 9a8b...                          |   -> AWS_SECRET_ACCESS_KEY
   # | project_id | ...                              |
   ```

   Or capture them without printing the secret to the terminal:

   ```bash
   read -r AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY \
     < <(openstack ec2 credentials create -f value -c access -c secret | tr '\n' ' ')
   export AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY
   ```

3. Find the endpoint: `openstack catalog show object-store`. Use scheme + host (+ port) **without** the
   `/v1/AUTH_<project>` suffix as `S3_ENDPOINT_URL`. In Swift a *container* is an S3 *bucket*.

## Client configuration

**Claude Code** — the server inherits the shell environment, so exporting the variables is enough:

```bash
claude mcp add bucket-manage \
  --env S3_ENDPOINT_URL=https://swift.example.com:8080 --env S3_BUCKET=my-bucket \
  -- uvx --from git+https://github.com/barozek90/mcp-bucket-manage mcp-bucket-manage
```

**Any client with an `mcpServers` JSON** (Claude Code `.mcp.json`, Claude Desktop, Cursor, ...) — see
[`examples/mcp-config.json`](examples/mcp-config.json):

```json
{
  "mcpServers": {
    "swift-s3": {
      "command": "uvx",
      "args": ["--from", "git+https://github.com/barozek90/mcp-bucket-manage", "mcp-bucket-manage"],
      "env": {
        "AWS_ACCESS_KEY_ID": "${AWS_ACCESS_KEY_ID}",
        "AWS_SECRET_ACCESS_KEY": "${AWS_SECRET_ACCESS_KEY}",
        "S3_ENDPOINT_URL": "https://swift.example.com:8080",
        "AWS_DEFAULT_REGION": "RegionOne",
        "S3_BUCKET": "my-bucket"
      }
    }
  }
}
```

`${VAR}` expansion is supported by Claude Code; for clients that don't expand variables, set the values directly
(and keep that file out of version control) — never commit credentials.

## Tools

Every tool that works on objects accepts an optional `bucket`; if omitted the *current bucket* is used.
Paths are relative to the bucket root. A leading `/` is ignored and `.` / `..` segments are rejected.

| Group | Tool | What it does |
|---|---|---|
| Session | `server_info` | Effective configuration (endpoint, region, current bucket, read-only, whether credentials are set). |
| | `list_buckets`, `get_current_bucket`, `set_current_bucket` | See and switch buckets. |
| Browse | `list_objects` | One level (folders + files) or `recursive`; paginated (`limit`, `next_token`). |
| | `find_objects` | Glob search (`*.csv`, `2024/*`) below a folder. |
| | `stat_object`, `folder_stats` | Metadata of a file; file count and total size of a folder. |
| Folders | `create_folder` | Create a (possibly empty) folder. Idempotent. |
| | `delete_folder` | Empty folder, or everything below it with `recursive=true`. Refuses the bucket root. |
| | `copy_folder`, `move_folder` | Copy / rename a folder tree (also into another bucket). |
| Files | `read_object` | Read content: UTF-8 as text, otherwise base64; truncated at a size cap. |
| | `write_object` | Create/replace a file from inline text or base64. |
| | `copy_object`, `move_object` | Copy / rename a file (also into another bucket). |
| | `delete_object`, `delete_objects` | Delete one / many files. |
| | `presign_url` | Time-limited GET or PUT URL. |
| Local ↔ bucket | `upload_file`, `download_file` | Single file (multipart for large files). |
| | `upload_folder`, `download_folder` | Whole directory trees; symlinks are skipped, unsafe keys are not written. |

Safety defaults: nothing is overwritten unless `overwrite=true`; multi-object operations check for conflicts first and
change nothing if there are any; `move_folder` deletes the source only after every copy succeeded; every tool carries MCP
annotations (`readOnlyHint` / `destructiveHint`) so clients can auto-approve reads and ask before deletes.

### How "folders" work

S3 and Swift have no real directories. A folder is a key prefix ending in `/`. Folders that contain files exist
automatically; `create_folder` writes a zero-byte marker object (`reports/2025/`) so an **empty** folder exists too.
Listing hides a folder's own marker, and moving/copying/deleting a folder carries its markers along.

## Security

* Credentials are read only from the environment and are never logged or returned by any tool.
* Tools that touch the local disk (`upload_*`, `download_*`) act with the privileges of the process running the server.
  An AI assistant influenced by untrusted content could be steered into uploading local files — set **`S3_LOCAL_ROOT`**
  to a dedicated directory to confine them, and use **`S3_READ_ONLY=true`** when writes are not needed.
* `presign_url` hands out capability URLs; anyone holding one can use it until it expires (`method="put"` is blocked in
  read-only mode).
* Give the credentials the least privilege you can (a project/user limited to the buckets you need).

## Troubleshooting

| Symptom | Likely cause / fix |
|---|---|
| `SignatureDoesNotMatch` | Wrong secret, or region/endpoint/addressing mismatch. Check `AWS_DEFAULT_REGION` (Swift `location`), `S3_ENDPOINT_URL` (no `/v1/AUTH_...`), `S3_ADDRESSING_STYLE=path`. |
| `AuthorizationHeaderMalformed` | Region mismatch — set `AWS_DEFAULT_REGION` to what the endpoint expects. |
| `InvalidAccessKeyId` | Keys are not valid for this endpoint/project; recreate with `openstack ec2 credentials create`. |
| TLS / certificate verify failed | Internal CA: set `S3_CA_BUNDLE=/path/to/ca.pem`. |
| `NoSuchBucket` | Wrong `S3_BUCKET`; use `list_buckets` / `set_current_bucket`. |
| Bulk delete rejected by the backend | Handled automatically — the server falls back to deleting objects one by one. |
| Old code after a push | `uvx` cached the build: use `uvx --refresh ...` or pin a tag. |

Implementation notes for S3-compatible stores: the client is configured with
`request_checksum_calculation="when_required"` / `response_checksum_validation="when_required"`, because the default
CRC32 checksums added by boto3 ≥ 1.36 are rejected by several S3 implementations.

## Development

```bash
uv sync                       # create .venv with runtime + dev dependencies
uv run pytest                 # tests run against moto's HTTP server mode (custom endpoint, path-style)
uv run mcp-bucket-manage --version
npx @modelcontextprotocol/inspector uv run mcp-bucket-manage   # try the tools interactively
uvx --from . mcp-bucket-manage --version                       # check the packaged entry point
```

Layout: `src/mcp_bucket_manage/{config,storage,server}.py` — `config` reads the environment, `storage` is the boto3
layer holding all folder logic, `server` registers the MCP tools (built on `mcp` ≥ 2, `MCPServer`).
