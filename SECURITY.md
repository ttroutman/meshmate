# Security and private reports

Report suspected disclosure of inbox contents, authorization failures, unintended radio transmissions or unsafe installation behavior privately. Use the repository's **Security → Report a vulnerability** option if enabled. Otherwise contact the maintainer privately. Avoid posting sensitive details in a public issue.

Include the version or commit, operating mode, relevant component, expected result and a minimal reproduction using invented identities. Remove tokens, keys, sender names, message bodies, channel secrets, local addresses and location data. Do not attach station databases, captures or unedited logs.

## Operating precautions

- Keep host configuration, service credentials, operator review files, state and backups outside the checkout. Use owner-only permissions for private files. Check the staged diff before publishing.
- Keep the administrative socket and dashboard restricted to trusted operators. Protect the GUI and its own archives independently.
- Use replay to reproduce failures. Keep production credentials away from development and CI environments.
- On a live deployment, the service user can run `python3 -m mesh_edge pilot kill` from the active release to stop MeshMate replies. This leaves the repeater's own forwarding service separate.
- Review [privacy and deletion](PRIVACY.md) and [deployment and recovery](DEPLOYMENT.md) before resuming service.
