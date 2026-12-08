# Authentik

Wizarr can create each invitee's login in [Authentik](https://goauthentik.io).
Jellyfin then signs people in through the Jellyfin LDAP plugin, which reads
Authentik's LDAP outpost. Wizarr uses Authentik's API for this, because the
LDAP outpost cannot create users.

## What happens on signup

1. The invitee chooses a username, email and password on the invite page (or
   signs in with Plex for a Plex + Jellyfin invite).
2. Wizarr creates the Authentik user, sets the password and adds the user to
   the groups you chose.
3. Wizarr makes the Jellyfin account as usual and sets its authentication
   provider to the LDAP plugin, so it signs in with the Authentik password.
4. If the Jellyfin account cannot be made, Wizarr deletes the Authentik user
   again, so the invitee can retry with the same username.

When you delete a user in Wizarr, or their access expires, Wizarr turns their
Authentik user off (it does not delete it). Turning a user back on in Wizarr
turns the Authentik user back on.

## Setup

### Authentik

1. Create a service account, for example `wizarr`.
2. Give it permission to view, add and change users, and to add users to
   groups (Directory → Users and Directory → Groups permissions, or a role with
   them).
3. Create an API token for it: Directory → Tokens and App passwords → Create,
   intent **API**.
4. Make sure the LDAP outpost's application allows the group your media users
   join.

### Jellyfin LDAP plugin

* **LDAP server**: your Authentik LDAP outpost.
* **LDAP Name Attribute**: `cn` (Authentik's username).
* **LDAP User Filter**: limit it to the group Wizarr adds users to, for example
  `(memberOf=cn=jellyfin,ou=groups,dc=ldap,dc=goauthentik,dc=io)`.
* Turning off "Enable User Creation" is fine: Wizarr creates the Jellyfin
  accounts.

### Wizarr

Settings → Authentik:

* URL and API token, then **Test Connection**.
* User type (External suits friends and family) and path.
* The groups every new user joins.
* "Switch Jellyfin accounts to LDAP login" (on by default).

Then turn on **Create Authentik login** when you create an invite.

## Moving existing members

### Plex members

For members who use Plex and need a Jellyfin account, make invites tied to
their Plex accounts:

* **Several at once**: Settings → Authentik → Plex Members lists every Plex
  member who has no Jellyfin account (an account with the same name) and no
  invite yet. Tick the members you want (or Select all; the filter box helps
  with long lists), choose the Jellyfin server and click Create Invites.
  Wizarr makes one single-use invite per member and lists the usernames with
  their links.
* **One at a time**: when creating an invite, select only the Jellyfin server
  and pick the member under **Existing member → Plex member**.

The invite page fills in the member's Plex username and locks it. Their
Jellyfin account and Authentik login get that same name, and Wizarr shows the
Plex and Jellyfin accounts as one person. Because the names match, watch-sync
tools such as JellyPlex-Watched pair the accounts by themselves: no user
mapping is needed.

### Existing Jellyfin accounts

If Jellyfin already has accounts for your members (for example made by hand,
with their watch history), hand each account over with an invite:

* **All at once**: Settings → Authentik → Existing Jellyfin Accounts → Create
  Invites.
* **One at a time**: pick the account under **Existing member → Existing
  Jellyfin account** when creating an invite.

When the member signs up, Wizarr renames their Jellyfin account to the
username they choose. The account keeps its ID, so its watch history,
settings and library access stay.
