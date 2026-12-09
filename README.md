# Internal server import

Select files already on 03 and register them in Web3FS. File bytes go locally
through the existing SGX backend into IPFS; the browser sends selections and
wallet signatures. Original files are unchanged.

## Start and use

First start the SSH tunnel, IPFS and SGX backend using the
[backend setup guide](https://github.com/nd-dsp-lab/web3db-fs-backend/blob/feature/sgx-besu-pinning/SETUP.md). Then:

```bash
cd /home/awang27/web3db-fs-besu/server-import
.venv/bin/python -m uvicorn app:app --host 127.0.0.1 --port 8800
```

Forward **8800** and open **http://localhost:8800**.

1. **Sign in → Verify**; approve two login messages.
2. Select files under **Server files**. Start with `welcome.txt` in `samples/`.
3. Set a destination folder and click **Import**.
4. In **Imports**, click **Approve** when requested for each file.
5. **Registered** means its matching Besu receipt succeeded. Confirmation checks
   run automatically while the page is open; a manual check is also available.

No regular frontend on 3000 is required. Use Ctrl+C to stop this website.

## Select a real source directory

Edit this project's ignored `.env`, then restart:

```dotenv
IMPORT_ROOT=/absolute/path/to/a/dedicated/import-directory
IMPORT_ALLOWED_WALLETS=0xYourWalletAddress
```

Every allowlisted wallet can read the same configured directory. The service
also needs OS read access. Do not use your whole home or a secrets directory.
Hidden files, symlinks, traversal paths and special files are rejected.

Current scope: individual files up to **16 MiB each**, at most 100 per batch,
processed one at a time. Browse subdirectories to select files; no recursive
folder imports yet. Files are read when their turn starts, not at selection.

## What the states mean

- **Reading & storing:** local file is passed to SGX for encryption and IPFS pinning.
- **Needs approval:** stored/pinned, but not registered on Besu yet.
- **Confirming:** waiting for the recorded transaction receipt.
- **Registered:** successful receipt and matching sender/contract/calldata verified.
- **Failed / Interrupted:** read the error; retry preparation only when appropriate.

A cancelled/rejected import can leave a pin. There is no blind automatic unpin,
since another upload may rely on the same CID. Originals are never deleted.

Jobs persist in `runtime/jobs.sqlite`; login tokens stay in memory. After a
restart, sign in again. Pending confirmations can resume. **Retry sending**
checks the chain and can resend only the same previously approved signed bytes;
it does not sign a new transaction. Signed bytes are retained privately in the
job database and omitted from API responses. Treat `runtime/` as private state.

## Configuration and development

The ignored `.env` already has the public Privy app ID and local backend/RPC URLs.
No private keys were copied. The backend and tunnel must be reachable for imports.
Run on `127.0.0.1`, using SSH/VS Code forwarding; this is an internal prototype,
not a public multi-tenant service. The source plaintext is already host-readable;
SGX encrypts the imported copy, not the existing source file.

Fresh installation requires Python 3.10+ and Node 20:

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
cp .env.example .env
# Fill the public Privy app ID and approved source/wallet settings.
cd frontend
npm ci
npm test
npm run build
cd ..
.venv/bin/python -m pytest -q tests
.venv/bin/python -m uvicorn app:app --host 127.0.0.1 --port 8800
```

The Python service serves the built frontend; daily use needs no Vite server.
On 03, Node 20 is available in
`/home/awang27/web2db-fs2/runtime/tooling/node_modules/.bin`.

The user completed sample registrations and checked downloaded contents. Fixes
include automatic receipt polling, safe identical-transaction retries, and a
Web3FS-style UI. Tests cover path/auth restrictions, signed transactions,
restarts and confirmation polling. Setup/check commands are in `COMMANDS.log`.

For all three research tasks and new-host instructions, see
[backend agent guide](https://github.com/nd-dsp-lab/web3db-fs-backend/blob/feature/sgx-besu-pinning/AGENT_SETUP.md). Large-file streaming, directory pagination,
per-user roots, quotas and pin cleanup are future work.


## Repository and review branch

Source repository: https://github.com/nd-dsp-lab/web3fs.node.
Review branch: `feature/server-import`. The 03 path above is the existing local
installation; a fresh clone can use any directory. Run its relative setup
commands from that clone. This repository does not contain the SGX backend,
IPFS runtime, file keys, login tokens or job database. Obtain the backend and
its configuration separately. The backend must include `/broadcast` and use
the intended Besu chain. Public deployment and large-file streaming are not
part of this internal prototype.
