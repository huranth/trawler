# trawler

Makes a [tokenharbor.ai](https://tokenharbor.ai) account, verifies the mail,
turns on free models, mints an API key and checks the key actually answers.
One after another, each from a fresh WARP exit. Around 90 seconds an account.

## needs

- Cloudflare WARP, connected, in proxy mode
- Python 3.11 or newer
- Chromium for playwright

## install

```bash
pip install -r requirements.txt
python -m playwright install chromium
winget install Cloudflare.Warp
warp-cli --accept-tos mode proxy
```

WARP stays connected in proxy mode on port 40000. Trawler talks
`socks5://127.0.0.1:40000`, so nothing else on the machine gets rerouted.

## run

```bash
python farm.py --1
python farm.py --20
python farm.py --100
python farm.py --10 --headed
```

`--100` means `--count 100`, give one or the other. No flag is 5.

`--headed` shows the browser. `--keep-warp` only rotates when signup asks for
a captcha -- quicker, but one exit starts collecting Turnstile after a signup
or two, so a long run spends the difference on retries.

## what happens per account

1. rotate WARP
2. signup precheck, rotate again if it wants a captcha
3. new mailbox, fill the form
4. press verify email, open the link
5. accept the privacy notice, turn on free models
6. mint the key, prove it against `/v1/models`
7. write the ledger row, then the key, then the session file

A failed step writes its reason and moves to the next account. Three tries
each by default.

## out

- `accounts/keys.txt` -- this run's live keys only. each run starts it empty.
- `accounts/ledger.jsonl` -- everything, forever: mail, password, epin, exit,
  key, model counts, failure reason
- `accounts/<mailbox>.state.json` -- saved browser session for that account

Old keys back out:

```powershell
Get-Content accounts\ledger.jsonl | % { ($_ | ConvertFrom-Json).key } | ? { $_ }
```

## exit codes

`0` every account landed, `1` at least one didn't, `2` config refused,
`130` ctrl-c.

## tweak

`config.json` overrides `config.py`. Everything has a default, so an empty
`{}` runs fine.

| key | default | job |
| --- | --- | --- |
| `count` | `5` | accounts per run when no flag |
| `headless` | `true` | `false` to watch |
| `retries` | `3` | tries per account |
| `out_dir` | `accounts` | where the files go |
| `timeouts.mail_wait` | `180` | seconds to wait for the mail |
| `timeouts.mail_poll` | `6` | seconds between mailbox checks |
| `timeouts.retry_backoff` | `3` | base seconds between tries |
| `warp.attempts` | `6` | precheck retries before an account is spent |

A wrong type or a zero is refused before anything runs, with the field named.

## limits

One run at a time. Two would clear the same `keys.txt` and interleave rows.

The selectors live in `config.py`. If they change their signup page, that is
where it breaks.

Free models run on the consent trawler accepts, and that consent says their
staff read free-route prompts and responses. Nothing here gets around that.

## gates

```bash
python -m pytest -q
python -m ruff check . && python -m ruff format --check .
mypy
python -m lizard -w -Ecognitive -C 8 --CogC 10 -a 4 -T nloc=30 .
python -m vulture .
semgrep scan --config p/default --metrics=off --error .
npx jscpd .
```
