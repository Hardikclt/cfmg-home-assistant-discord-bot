# Home Assistant Discord Bot

Run `/help` in the configured command channel to see commands and options. The bot registers commands in one Discord server and accepts them in one channel. Threads have their own channel IDs and are outside that scope. The command picker may show the commands elsewhere in the server.

## Configure your own settings

Open the installed app's **Configuration** tab in Home Assistant. Fill in all three fields with your Discord application's bot token, your Discord server ID, and the ID of your command text channel. Use the existing fields if you edit the options in YAML, with quotes around the IDs.

```yaml
discord_token: ""
guild_id: ""
command_channel_id: ""
```

Home Assistant stores these settings for your installation. Keep your tokens, printer setup keys, server and channel IDs, and other private values out of the repository's `config.yaml` and Git commits. [Home Assistant app options](https://contributors.home-assistant.io/apps/guides/options/)

Leave unused feature settings at their defaults. To enable a feature, use the channel and role IDs from your Discord server, the entities and camera calibration from your Home Assistant installation, or the setup key for your own printer account, as applicable.

## Discord setup

1. Create a Discord application and open its **Bot** settings. Copy the bot token directly to the app's `discord_token` setting in Home Assistant. Protect app backups since they can contain local settings.
2. Enable **Server Members Intent** on the **Bot** page for member events and member lookup. Leave **Message Content Intent** disabled. Leave the **Interactions Endpoint URL** empty so Discord delivers commands over the Gateway. [Discord bot setup](https://docs.discord.com/developers/quick-start/getting-started)
3. Under **Installation**, use **Guild Install** with the `bot` and `applications.commands` scopes. Give the bot **View Channel** and **Send Messages** in the command channel and any configured welcome channel.
4. Turn on Developer Mode in Discord. Copy the server ID to `guild_id` and the text channel ID to `command_channel_id` in the app's configuration. Enter IDs as strings, including individual role and category IDs.
5. Save the app configuration and start or restart the app. Try `/help` in the command channel and check the app log if the command fails.

### Access settings

| Option | Purpose |
| --- | --- |
| `allowed_category_ids` | Discord categories that can contain the private command channel for `/anyone` and `/laser`. An empty list blocks those requests. |
| `allowed_role_ids` | Optional additional role check for occupancy and laser commands. An empty list lets eligible users in the approved channel use these commands. |
| `admin_role_ids` | Roles permitted to manage guild points and send manual welcomes. Discord administrators also qualify. |
| `welcome_channel_id` | Text channel for new-member welcomes and messages from `/welcome`. Leave blank to disable welcomes. |

For occupancy and laser commands, put the command channel in a listed category and deny **View Channel** to `@everyone`. Give only the intended members access. The bot checks permissions before reading or sharing status. Where it can verify member access but lacks permission to post the status in the channel, it can reply privately. Review channel permissions and the app log if requests are denied.

## Occupancy

Set `occupancy_entity_id` to the Home Assistant `sensor` entity that provides your occupancy data. Leave it blank to disable `/anyone`. Once configured, choose a room with autocomplete or omit it to check all configured rooms.

The bot reads the entity from the Home Assistant state API. Your Home Assistant setup supplies the detection sources and builds the state attributes below. A template sensor can build the summary from your existing detections. Refresh the snapshot at least once per minute, and use actual detection timestamps for evidence. [Home Assistant template integration](https://www.home-assistant.io/integrations/template/)

This example shows the state response shape with a single synthetic room. The timestamp strings illustrate the format and should come from your running integration.

```json
{
  "state": "detected",
  "attributes": {
    "schema_version": 1,
    "updated_at": "2026-01-01T12:00:00Z",
    "last_detected_at": "2026-01-01T11:59:55Z",
    "rooms": {
      "example_room": {
        "name": "Example room",
        "active": true,
        "complete": true,
        "configured_sources": 1,
        "available_sources": 1,
        "active_detected_at": "2026-01-01T11:59:55Z",
        "last_detected_at": "2026-01-01T11:59:55Z"
      }
    }
  }
}
```

- Supply 1–30 rooms keyed by stable strings. Use real booleans for `active` and `complete`, and whole numbers from 0 to 30 for source counts. The available count is at most the configured count. Mark a room active only when an available person sensor currently detects someone. Mark it complete when its configured person sensors are reporting.
- Use timezone-aware ISO 8601 timestamps. The bot accepts snapshots up to 90 seconds old and requires an active person detection within 120 seconds to report current occupancy. Use `null` for an unknown timestamp. Recording history in `last_detected_at` lets the bot show when someone was last seen.
- For optional speech detection, include `speech_configured_sources` and `speech_available_sources` with the same count rules. Use `available_speech_at` for the latest speaking event from an available source and `last_speech_at` for the latest recorded speaking event.
- Speech produces a qualified reply because speakers or TVs can trigger detections. A negative reply means the sensors detected no people. An active flag with stale evidence yields an uncertain reply.

## Laser status

To enable `/laser`, configure occupancy, set `laser_camera_entity_id` to a Home Assistant camera entity, and set `laser_room_key` to its room key in the occupancy snapshot. The app reads JPEG snapshots in memory and reports derived status.

Set `laser_panel_calibration` to a JSON string with the reference image `width` and `height`, plus `lcd`, `bezels`, `lid`, and `stop_button` regions. Use a fixed, unobstructed camera view. The detector expects a blue LCD backlight and uses the bezel, lid, and red stop button as reference regions. The reference view must be at least 640 × 360, have a width-to-height ratio between 1.74 and 1.81, and contain at most 12 million pixels. Each box uses integer coordinates `[x0, y0, x1, y1]` with the origin at the upper left and the right and bottom edges excluded. `bezels` is a list of one or more boxes. Measure the regions on your own image using the camera's unpadded view.

The bot estimates whether the LCD appears lit from the camera view. Unclear images, stale observations, or incomplete presence data can produce an unavailable reading. Verify the result under your usual lighting and camera conditions. If the panel appears lit and the room remains clear of person detections for at least 45 seconds, the app creates a Home Assistant persistent notification. Treat these observations and notifications as advisory. Operators should remain in the room and watch the laser throughout every run.

## Bambu Studio sign-in

To offer `/printer-login` for a printer account you administer, set `bambu_login_enabled` and enter the Base32 authenticator setup key in `bambu_totp_setup_key`. Give `printer_login_role_ids` the roles that may request a code. Protect the setup key like the account password.

A shared reply requires an explicit denial of **View Channel** to `@everyone`, an explicit grant to at least one login role, and a verified list of readers. Login roles are approved readers. You can add other role readers with `printer_login_viewer_role_ids` and direct member readers with `printer_login_user_ids`. Only the roles in `printer_login_role_ids` grant permission to run the command. If channel readers cannot be verified, the bot sends the code privately to the authorized requester.

## Welcomes, guild points, and wishlist

When `welcome_channel_id` is set, the bot welcomes new human members there. A configured admin can also run `/welcome` for up to ten members. Discord defaults the command to members with **Manage Server** permission. If your configured admin roles lack that permission, adjust command visibility under the server's integration settings.

Guild points are visible in the command channel.

- `/leaderboard` lists the ten highest positive totals.
- `/points [member]` shows your total or another member's total.
- `/points-history [member]` shows the latest five changes and any public reasons.
- `/award-points member amount [reason]` and `/remove-points member amount [reason]` require a configured admin role or Discord administrator permission. Another admin must apply changes to an admin's own balance.

The equipment wishlist can be edited by members who can use commands in the configured channel.

- `/wishlist list [page]` shows equipment, item IDs, estimated prices, and priorities.
- `/wishlist add item [price] [priority]` adds an item. Prices are in USD and priorities are High, Medium, or Low.
- `/wishlist price item_id [price]` updates or clears the price.
- `/wishlist priority item_id [priority]` updates or clears the priority.
- `/wishlist remove item_id` removes an item by its ID.

Points and wishlist data persist in `/data/guild_points.sqlite3` and `/data/equipment_wishlist.sqlite3`. Include app data in Home Assistant backups to keep those records.
