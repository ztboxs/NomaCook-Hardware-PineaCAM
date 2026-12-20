# NomaCook PineaCAM Bridge Rules

## Scope

This repository implements only the NomaCook device-side Bridge for OpenBMB PineaCAM.
It connects CPM Harness HTTP tools on the board to the NomaCook Backend CAM tool contract.
Backend, App, NomaCook AI, Raspberry Pi and OpenBMB model services remain external.

## Workflow

Work is coordinated by the CTO in `ztboxs/nomacook-workspace`.
Read the task section in `features/F-016-pineacam-cooking-companion/feature.md` and
`management/contracts/CONTRACT-PINEACAM-TOOL-001.md` before changing code.

Work on the branch named in the task and open a PR to `master`. Do not merge the PR,
push directly to `master`, deploy the board, or install software on a real device.

## Boundaries

- Target hardware is OpenBMB PineaCAM, Ubuntu 22.04 aarch64, MaixCAM2-compatible.
- CPM Harness owns the board camera, microphone and speaker during real-time interaction.
- The Bridge exposes local HTTP tools for Harness and calls only the approved NomaCook
  Backend CAM tool contract.
- Backend remains the only business-state authority.
- First phase does not start NomaCook AI Worker, call `/api/ai/v1`, or use NomaCook LiveKit.
- First phase does not call MAP image APIs directly from the Bridge.

## Security and privacy

Never commit API keys, device access tokens, MAP credentials, Wi-Fi passwords, certificates,
private keys, raw audio/video, runtime databases or complete production logs. Device tokens
must stay in a private runtime directory. Logs must be redacted.

Do not modify `/maixapp/modelbest/` OTA-managed files. Respect the board media-device
exclusive-use rule and `/maixapp/modelbest/run/busy` when a board integration is added.

## Verification

Start with host-side fake Backend tests and JSON contract tests. ARM64 dependency checks and
real board steps are separate evidence. A host fake or unit test does not prove real PineaCAM,
MAP, Backend deployment or cooking acceptance.
