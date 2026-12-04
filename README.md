# tokenharbor farmer

Creates accounts and mints one API key each, rotating Cloudflare WARP between
accounts so every signup leaves from a fresh address. Roughly 90 seconds an
account.

Per account: WARP rotate, precheck gate, signup, press `Verify email` twice
(their first press is swallowed), confirmation link, enable free models, mint
the key, validate it against `/v1/models`, then write it out.

## install

```
pip install -r requirements.txt
python -m playwright install chromium
winget install Cloudflare.Warp
warp-cli --accept-tos mode proxy
```

WARP stays in proxy mode on `socks5://127.0.0.1:40000`, so the farmer never
changes the machine's routing. `warp-cli registration delete` plus
`registration new` is the rotation.

`config.py` holds every default; `config.json` only overrides what differs on
this machine (the WARP binary, the batch count).

## run

```
python farm.py --100
python farm.py --10 --headed
python farm.py --50 --keep-warp
```

`--keep-warp` rotates only when the site's signup precheck asks for a captcha.
Faster, but one exit starts collecting Turnstile after a signup or two, so a
long run spends the difference on retries.

`--100` is shorthand for `--count 100`; give one or the other. Exit code 0
means every account in the batch minted a live key, 1 means at least one did
not, 2 means the config was refused before anything ran.

## output

- `accounts/keys.txt` - live keys from this run only, one per line; each run
  starts the file empty, the ledger keeps what earlier runs minted
- `accounts/ledger.jsonl` - full record per account: address, password, epin,
  exit address, confirm and free-model state, key, model counts, failure reason
- `accounts/<mailbox>.state.json` - browser session for that account

Free models run on the consent the farmer accepts, and that consent says
free-route prompts and responses are kept and read by staff.

## gates

```
python -m pytest -q
python -m ruff check . && python -m ruff format --check .
mypy                         # strict, shipped modules, config in pyproject
python -m lizard -w -Ecognitive -C 8 --CogC 10 -a 4 -T nloc=30 .
python -m vulture .          # paths, confidence and decorator skips in pyproject
semgrep scan --config p/default --metrics=off --error .
npx jscpd .                  # thresholds in .jscpd.json
```

## files

| file | job |
|---|---|
| `farm.py` | loop, retries, ledger, exit code |
| `th.py` | signup, verify mail, confirm, free models, mint |
| `mailboxes.py` | tempmail.plus inbox |
| `warp.py` | WARP control, exit address, precheck gate |
| `config.py` | every default, validation, config merge |
| `config.json` | operator overrides only - local WARP path |
