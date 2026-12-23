# Signing setup

[release.yml](../../.github/workflows/release.yml) builds without signing until these values exist. SignPath can't open an Inno Setup installer, so each release has two signing requests: first the two programs, then the installer that contains them. Both need a manual approval in SignPath.

In SignPath, after the project is approved:

1. Link the predefined trusted build system **GitHub.com** to the project.
2. Use the project slug `agent-babysitter` and the signing policy slug `release-signing`.
3. Add two artifact configurations with the slugs `app` ([app.xml](app.xml)) and `installer` ([installer.xml](installer.xml)).
4. Create an API token for a user who may submit signing requests.

In GitHub, under **Settings > Secrets and variables > Actions**:

- Variable `SIGNPATH_ORGANIZATION_ID`: the organization ID from SignPath
- Secret `SIGNPATH_API_TOKEN`: the API token. Never put it in a file.

Not tested yet: Inno Setup fills the product name and version of the installer with spaces at the end. If SignPath refuses the installer because of that, change the two restrictions in `installer.xml` together with SignPath's support.
