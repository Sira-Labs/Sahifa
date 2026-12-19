# Spec 038 — The alerts page in the console

Sprint 8, story S8-2b (the console half named in spec 035's out-of-scope list). Depends on spec
035 (the alert routes), spec 016 (workspaces and roles), spec 018 (audit log). Packages: `web/`,
`docs/`. No API change, no migration.

Status: written and implemented by the nightly run of 18 December 2026 (ADR-0016).

## Goal

A workspace's alert channels and what they sent are visible and manageable in the app: a page
`/alerts` lists the channels (an email address or a webhook URL) with their kind, signing-secret
variable and on/off state, lets an admin add a channel, switch one off or on, or remove it, and
shows the 200 most recent alerts with their event, delivery status, attempts, time sent and the
last error. A viewer reads the page; the buttons that change something are disabled and say that
an admin of the workspace is needed.

## User story

As a data steward, I want to see on one page where my workspace's alerts go and what they sent,
so that I can tell a colleague's address and switch a noisy webhook off without editing
environment variables through an API client.

## Interface

### Route

`/alerts`, in the app layout; the header's navigation carries an "Alerts" link for everyone
(after "Connections").

### Page

- **Head**: eyebrow "Notifications", heading "Alerts", and a sentence on what is sent where: one
  alert per change (a finding opened, a finding reopened, the store's score dropped beyond its
  interval) to every enabled channel; the facts an alert carries, never a value from the data.
- **Add a channel** (`<form>`, label "Add an alert channel"), shown only to someone who
  administers at least one workspace (role `admin` in one of their workspaces):
  - **Kind** (`email` or `webhook`); **Email address** or **Webhook URL** (a `type="email"` or
    `type="url"` input, placeholder as in spec 035's examples);
  - **Signing secret variable (optional)**, only for a webhook: the name of a
    `SAHIFA_ALERT_*` variable, never a secret;
  - **Send alerts to this channel** (checked: `enabled: true`);
  - **Workspace**, only when the person is admin of more than one: preselected to the header's
    workspace filter when that is one they administer, else their default workspace;
  - **Add channel**. On success the fields are cleared, the channel list and the audit log are
    read again and the new channel appears in the table. An error from the API is shown in the
    form as the API's message; the typed values stay.
- **Channels table** ("Alert channels"): Target, Kind (Email/Webhook), Signing secret
  (`secret_ref` or "—"), Workspace (only when the person sees more than one), Status (chip
  `On`/`Off`), Added, and the actions **Switch off**/**Switch on** and **Remove**, named for
  the target. For someone below admin both are disabled, with `title` naming what is missing:
  the editor note ("Only a workspace admin can change alert channels.") for an editor, the
  viewer note of spec 016 for a viewer. Empty: "No alert channels yet" with who adds one.
- **What was sent**: heading "What was sent", the note that these are the 200 most recent alerts,
  newest first; a **Channel** select (all channels or one) and a **Status** select (All, Pending,
  Sent, Failed); the table "Alerts, newest first": Created, Event
  (Finding opened / Finding reopened / Score dropped, any other value as the API sent it),
  Channel (the channel's target), Workspace (when more than one), Status (chip Pending, Sent,
  Failed; any other value in a muted chip), Attempts, Sent, Error ("—" when none). Markup in
  the error is text. Empty: "Nothing was sent yet."; when the header workspace or a filter is
  set and nothing matches: "None of the 200 most recent alerts match.".

### API client (`web/src/api.ts`)

`listAlertChannels(workspaceId?)`, `createAlertChannel(body)`, `setAlertChannelEnabled(id,
enabled)`, `deleteAlertChannel(id)`, `listAlertDeliveries({channel_id, status_filter})` — the
five routes of spec 035 as they are, with the types `AlertChannel`, `AlertChannelCreate`,
`AlertDelivery`, `AlertDeliveryFilters` in `web/src/types.ts`.

## Behaviour

1. **The API decides.** The page sends only the routes of spec 035; the API's role check (admin
   to change, viewer to read), its validation (422), its conflict (409) and its audit entries are
   as they are. The page disables what the API would refuse and says why, as spec 016 does.
2. **One channel per form.** The form creates one channel with the fields shown: `kind`,
   `target` (trimmed), `secret_ref` only for a webhook with a value, `enabled`, and
   `workspace_id` only when the person administers more than one workspace.
3. **Changes read the lists again.** A create, toggle or removal invalidates the channel list,
   the delivery list and the audit log; the tables show the API's answer afterwards.
4. **The deliveries are filtered by the API.** The Channel and Status selects are query
   parameters of `GET /api/alerts/deliveries` (`channel_id`, `status_filter`). The route has no
   workspace parameter; the page narrows the 200 newest to the header's workspace itself (no
   API change in this story). When that narrowing drops rows of other workspaces, the page
   says so under the table note: "Only this workspace's alerts among the 200 most recent of all
   your workspaces are shown; alerts of this workspace older than those are not listed." —
   otherwise the list would look complete for the workspace (review of #97). A channel filter
   that is no longer listed — its channel was removed, or the header switched to a workspace
   that does not list it — is not applied: the select shows "All channels" and the request
   carries no `channel_id`, so the select and the request agree.
5. **A viewer reads, an editor reads, only an admin changes.** No form and disabled buttons for
   a viewer or an editor; `title` names the reason. The form appears when the person
   administers at least one workspace, and its workspace select lists only those workspaces:
   the header filter preselects the workspace when they administer it, otherwise their default
   workspace, so a channel never goes to a workspace they only read.
6. **Errors are shown where they happen.** A failed list shows the error panel with Retry; a
   failed create shows the API's message in the form; a failed toggle or removal shows it on the
   row; the other rows stay. A row shows one error at a time — its most recent action's:
   starting a toggle or a removal clears the other action's error, and a successful action
   clears it too (review of #97).
7. **Invariant.** The page reads and changes only the alert routes; no secret value is shown or
   sent — `secret_ref` is a variable's name.

## Acceptance criteria

- [x] `/alerts` lists channels (target, kind, signing secret, status, added) and the deliveries
      (created, event, channel target, status, attempts, sent, error), newest first.
- [x] An admin can add an email or webhook channel (secret variable for a webhook only, enabled
      box, workspace select only for several administered workspaces); the POST body carries
      exactly those fields.
- [x] An admin can switch a channel off and on and remove it; the list shows the result.
- [x] A viewer and an editor see no create form, their buttons are disabled and the `title` says
      why (editor: an admin is needed; viewer: the note of spec 016).
- [x] Channel and Status narrow the deliveries through the API; the header's workspace narrows
      them to that workspace and adds the Workspace column.
- [x] Empty lists say what is missing; a failed list shows the error panel with Retry; a
      refused create shows the API's message and keeps the form usable; a failed toggle shows
      on its row.
- [x] Markup in a delivery's error text is rendered as text.
- [x] `pnpm lint`, `pnpm typecheck` and `pnpm test` pass. No API, schema or dependency change.

## Test cases

Unit (`web/src/__tests__/Alerts.test.tsx`), rendering the app at `/alerts` with a stubbed
`fetch`: `lists the channels and what they sent, newest first, with the event and the status`,
`lets an admin add a webhook channel with its signing-secret variable`,
`adds an email channel without a signing secret and can leave it switched off`,
`shows an admin's error from the API and leaves the form usable`,
`lets an admin switch a channel off and remove another`,
`narrows the deliveries through the API by channel and status`,
`a viewer reads the channels and the deliveries, with the buttons disabled and the reason`,
`an editor cannot change channels either, and is told that an admin is needed`,
`names each item's workspace and narrows the deliveries to the chosen one`,
`says what is missing when nothing is configured and when the API fails`,
`renders markup from an error as text`,
`drops the channel filter when the filtered channel is removed or the header workspace changes`,
`shows a failed toggle or removal on its row and leaves the other rows alone`,
`shows the error of the last action on a row, and a successful action clears it`,
`says when the header workspace narrows the 200 most recent alerts of all workspaces`,
`says when a filter matches none of the 200 most recent alerts`.

## Out of scope

- Per-channel event filters, a digest or quiet hours: spec 035's out-of-scope list.
- Moving a channel to another workspace: `/workspaces` (spec 016).
- A workspace-parameterised deliveries route: a small API change for another story; the page
  narrows the list it gets.
- Showing a delivery's payload or the finding it points at: the payload is not repeated by
  `GET /api/alerts/deliveries` (spec 035).
