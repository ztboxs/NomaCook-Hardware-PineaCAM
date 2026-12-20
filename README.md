# NomaCook PineaCAM Bridge

Independent device-side Bridge for OpenBMB PineaCAM. The Bridge will expose CPM Harness
HTTP tools and call the NomaCook Backend CAM tool contract.

## Status

Repository registered for F-016. Implementation has not started.

## Scope

- CPM Harness local HTTP tools
- NomaCook Backend HTTPS client
- Device-token private storage
- Request idempotency and timeout handling
- Error responses suitable for model speech
- Host fake Backend tests
- PineaCAM Ubuntu 22.04 aarch64 runbook

The first phase uses CPM Harness with MiniCPM-o 5 for real-time vision and speech. This
repository does not run NomaCook AI Worker, `/api/ai/v1`, NomaCook LiveKit or a database.

## References

- `nomacook-workspace/features/F-016-pineacam-cooking-companion/feature.md`
- `nomacook-workspace/management/contracts/CONTRACT-PINEACAM-TOOL-001.md`
- https://github.com/TheNight-Watch/pineacam-docs
