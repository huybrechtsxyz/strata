What is risky in the `main` workspace:

- `security-kv` (the key vault) holds the secrets every other resource reads. Replacing or destroying it breaks
  every deployment of this workspace until the secrets are restored: always high risk.
- `web-storage` holds data. A replace loses it unless it was backed up first.
- `edge-waf` (the application gateway) is the only way in. A replace means downtime for every customer behind it.
- `web-vm` runs two instances (`count: 2`). Replacing one at a time is routine; replacing both in one plan is not.
