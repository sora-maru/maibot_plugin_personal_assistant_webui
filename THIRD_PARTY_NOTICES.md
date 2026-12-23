# Third-party notices

## Personal Assistant

The reminder implementation in `plugin.py` and `personal_assistant_core/` is derived from LDrumDusk's
`maibot_personal_assistant`, available at
https://github.com/LDrumDusk/maibot_personal_assistant .

The upstream repository is licensed under the MIT License. Its copyright and
license notice are retained in `LICENSE`. This fork adds a MaiBot WebUI task
manager and adapts the plugin manifest and documentation for this distribution.

Version 1.6.0 targets MaiBot v1.5.0, WebUI 1.10.12 and Plugin SDK v2.24.0.
The plugin declares Host 1.4.9–1.5.99 and SDK 2.23.0–2.24.99 compatibility;
MaiBot v1.5.0 itself requires SDK 2.24.0 or later. Compatibility tools
read a separately supplied upstream checkout; this package does not bundle the
Host or SDK source. SDK dependencies are installed by the runtime/developer.
This fork isolates reminder capture windows by platform, stream, group and user,
skips malformed reminder times and distinguishes delivery from post-delivery errors.

Version 1.6.0 modularizes the derived implementation and adds weekday/weekly
recurrence, pause/resume, safe cleanup and atomic task persistence. The response
splitter reproduces MaiBot response-splitting rules; Host/SDK sources and
GitHub Actions workflow files are not bundled into plugin runtime dependencies.
