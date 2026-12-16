# Testing Windows GUI MCP

For each code commit, run the core Windows matrix and inspect the **tested commit ID** in each receipt. Run the full matrix on the exact release candidate before publishing. Check the [Actions index](https://github.com/ruol1/windows-gui-mcp/actions/workflows/ci.yml) for missing, duplicated or rejected environments. A red earlier revision remains part of the history even if a later fix is green.

## Local checks

Use one regression process at a time. Each run uses a single dedicated headless browser profile, a lock and a disposable context for every case. A crash ends that run. Never point the fixture at a personal browser or attach the suite to a live service.

```powershell
$env:CI = 'true'
python -X utf8 tests/run_tests.py --browser edge --live-cdp --report build/edge.json
```

Choose `chrome` or `edge` for a required browser. Only `auto` may select the other browser. A missing executable or a mismatched CDP product fails an explicit selection. Use `none` without `--live-cdp` for a degradation run. It intentionally skips the browser context cases and still exercises the offline paths. The report distinguishes those skips from live coverage. Install Node for the extension VM tests. The plugin itself does not require Node.

The optional report contains tool versions, tested SHA, system build, native CPU, Python process architecture, selected driver, elevation, locale, dependencies, CDP product, case counts, skipped cases and content-free desktop observations. Hardware availability and human action cannot be inferred from a successful assertion. A foreground change is an observation with unknown attribution. The observer reads the clipboard sequence number only.

## Hosted checks

[Standard public runners](https://docs.github.com/en/actions/reference/runners/github-hosted-runners) keep untrusted test code off personal machines. Each job checks out one revision with read-only repository access. The workflow computes all commits in a push, or the pull request commits and integration merge. A new test branch starts at the main merge base. Oversized matrices fail visibly. Split large pushes before the 256-job limit.

| Lane | Actual Windows target | Python | Browser | Dependencies |
| --- | --- | --- | --- | --- |
| server22 | Server 2022 x64 | 3.10 | Chrome | compatible, core |
| server25 | Server 2025 x64 | 3.14 | Edge | compatible, core |
| arm64 | Windows 11 ARM64 | 3.13 native | Edge | compatible, core |
| minimum | Server 2022 x64 | 3.10 | Edge | lowest supported SDK and Pillow |
| optional | Server 2025 x64 | 3.11 | Chrome | NumPy and OpenCV installed |
| standard | Server 2025 x64 | 3.12 | Chrome | compatible |
| offline | Server 2022 x64 | 3.13 | disabled | compatible |
| exploratory | Server 2025 x64 | 3.15 | Chrome | manual only |

Pushes to main and codex branches and PRs targeting main run the first three lanes. In **Run workflow** select a lane or all lanes. `core` runs the regression suite, `install` adds standalone wheel and multi-client migration checks, `stability` adds repeated stdio startup and shutdown. `full` with `all` runs the first seven lanes with both additional checks. A targeted rerun is useful for diagnosis. Release approval requires the complete set on one SHA.

The wheel probe installs the wheel twice in a clean target and initializes the server from outside the checkout. It uses the current lane's dependencies, disables automatic driver downloads, lists all tools and verifies process shutdown. JSON and TOML migration tests use temporary client roots with non-ASCII characters, spaces, existing entries and recoverable backups. The repeat check is a startup smoke test. Long-running memory, handle and session stability need separate measurements.

## Evidence boundaries

- **Real in CI** includes Windows API calls, PowerShell worker tests, isolated CDP, configuration fixtures and package startup in the selected lanes.
- **Simulated** includes browser extension events in Node, injected time, cancellation, mocked foreground switches, UIA responses and Office fault cases.
- **Degraded** paths must report the actual fallback and any skipped work. Claims of live extension or live Office coverage require a dedicated run.
- **Dedicated interactive checks** include physical input and Esc, active-window ownership, real extension prompts, Office coediting and unsaved data, end-to-end UIA, WGC, mixed DPI, multiple monitors, HDR, GPU, elevated apps, alternate locales and genuine concurrent user activity. Use owned samples. Record protected data, side effects, expected stops and user-visible changes separately.
- Keep local service configuration, credentials, screenshots, application text and private evaluation fixtures out of the public test results. Only add a dependency to the runtime if it is strictly required by the plugin.
