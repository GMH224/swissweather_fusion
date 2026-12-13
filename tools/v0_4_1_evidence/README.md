# v0.4.1 evidence scripts (security review)

Scripts behind the v0.4.1 security release. They are not part of the
integration and never run in Home Assistant. Set `SWF_TREE` to an unpacked
release folder (default: this release) and `SWF_WORK` to a scratch folder.
Run them with `python3 -I` so nothing in the current folder is imported.

| Script | Question | Result (release audit v0.4.1) |
|---|---|---|
| `capture_seeds.py` | pytest plugin: record the real arguments each parser receives during the test suite (fuzz seeds) | §2 |
| `fuzz_parsers.py N` | Structure-aware mutation of every parser's input, N cases each: unexpected exceptions, NaN/inf in the output, slow calls | §2, §5 |
| `radar_attack_files.py bomb external extlink vds loop seed` | Build hostile but valid radar files | §2, §5 |
| `radar_fuzz.py seed.h5 START STOP [extra...]` | Byte-mutate a radar file deterministically and read each through `CombiPrecipClient.extract_from_bytes`; pass = this process never dies or hangs and every failure is a ValueError | §5 |
| `key_leak.py` | Does a meteoblue 401 put the API key into the error sensor? (local server, fake key) | §2, §5 |
| `big_body.py` | Memory needed by aiohttp's unbounded `resp.json()` for a 380 MB body | §2 |
| `check_real_radar.py <release> [file.h5]` | Does the worker accept the newest real CombiPrecip file and return it unchanged? (needs internet, h5py) | §4, §8 |
| `mutations.py` | The 32 deliberate code breaks of §6; each must fail the suite | §6 |

Order for the parser fuzz:

    SWF_WORK=/tmp/w PYTHONPATH=tools/v0_4_1_evidence:. python3 -m pytest -q -p capture_seeds tests
    SWF_WORK=/tmp/w python3 -I tools/v0_4_1_evidence/fuzz_parsers.py 3000

The two radar reproducers from the review are in
`tests/fixtures/radar_security/` and are part of the test suite.
