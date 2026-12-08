# Home Assistant Discord Bot

A Home Assistant OS app that adds slash commands to one Discord server. Members can manage an equipment wishlist and see guild points. Optional integrations provide member welcomes, occupancy reports, laser status, and Bambu Studio sign-in codes.

## Install

The app runs on Home Assistant OS 2026.10.0 or later on `amd64` and `aarch64`.

1. Clone the repository or download it from GitHub. Copy the `addons/cfmg_occupancy` folder to `/local_apps` on Home Assistant OS. [Home Assistant local app guide](https://contributors.home-assistant.io/apps/first-app/#1-get-access-to-the-local-apps-folder)
2. In Home Assistant, open **Settings → Apps → Install app** and choose **Check for updates** from the menu. Select **Home Assistant Discord Bot** under **Local apps**, then select **Install**.
3. Create a Discord application and configure its token, server ID, and command channel ID in the Home Assistant app. The [setup guide](addons/cfmg_occupancy/README.md) covers Discord permissions and optional features.
4. Start the app and run `/help` in your configured Discord channel.

If your Home Assistant instance can clone the Git repository directly, add its URL under **Repositories** in the app store menu and install the app from there. For a private repository, the local-copy instructions above use your existing GitHub access. [Home Assistant repository guide](https://contributors.home-assistant.io/apps/guides/repository/#add-a-repository-to-home-assistant)

## Run the tests

Use a Python 3.13 virtual environment and run these commands from the repository root.

```sh
python -m pip install -r addons/cfmg_occupancy/requirements.txt
python -m unittest discover -s tests
```
