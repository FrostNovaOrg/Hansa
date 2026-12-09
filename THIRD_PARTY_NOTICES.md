# Third-party notices

Hansa is licensed under the [MIT License](LICENSE) and draws on the projects below.

## OpenAI Codex

[OpenAI Codex](https://github.com/openai/codex) is licensed under the [Apache License 2.0](LICENSES/Apache-2.0.txt).

Copyright 2025 OpenAI

Hansa adapted the fixed policy prompt (`REVIEW_POLICY`) and the risk and authorization rules enforced in `hansa/auto_approve/classifier.py` from the policy of Codex's guardian approval reviewer and changed them for Hansa.

## noppu-labs/opencode-cache-manager

[noppu-labs/opencode-cache-manager](https://github.com/noppu-labs/opencode-cache-manager) is licensed under the MIT License.

Copyright (c) 2026 Noppu Labs

The project informed the design of `hansa/acp_host/keepalive.py` for keeping a provider's prompt cache warm.

## luongnv89/pi-extensions

[luongnv89/pi-extensions](https://github.com/luongnv89/pi-extensions) is licensed under the MIT License.

Copyright (c) 2024 luongnv89

The project, under the name used when `hansa/acp_host/keepalive.py` was written, informed the design for keeping a provider's prompt cache warm.

Code from FrostNovaOrg/AutoKimi comes from the same authors under the same MIT license as Hansa.

## MIT License

This license text applies to noppu-labs/opencode-cache-manager and luongnv89/pi-extensions with their respective copyright lines above.

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
