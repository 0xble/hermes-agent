# Retired WhatsApp bridge semver backport

Fork patch identity: `upstream-dependency-security`.

Contract tests: none. Upstream supplies the entire bridge lockfile.

The fork [backported semver 7.8.6](https://github.com/0xble/hermes-agent/commit/ffdec45fde3f548aff4ca572cc859ebe86284a9f)
for [GHSA-rfgr-cjwv-66j6](https://github.com/advisories/GHSA-rfgr-cjwv-66j6).
Hermes v1.0.7 included the [upstream fix](https://github.com/NousResearch/hermes-agent/commit/7a3334775665b67665b1d11445063f283cf33128).
The version, registry URL and integrity hash in `scripts/whatsapp-bridge/package-lock.json`
match upstream. Keep the upstream pin and this record of the original commit trailer.

For a future backport, copy only the affected entries from a released upstream
commit. Retire the backport when the fork includes that commit and the entries match.
