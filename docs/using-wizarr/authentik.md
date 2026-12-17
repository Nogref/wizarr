# Authentik

Wizarr can create each invitee's login in [Authentik](https://goauthentik.io).
Jellyfin then signs people in through the Jellyfin LDAP plugin, which reads
Authentik's LDAP outpost. Audiobookshelf signs them in through Authentik with
OpenID Connect. Wizarr uses Authentik's API for this, because the LDAP outpost
cannot create users.

## What happens on signup

1. The invitee chooses a username, email and password on the invite page (or
   signs in with Plex for a Plex + Jellyfin invite).
2. Wizarr creates the Authentik user, sets the password and adds the user to
   the groups you chose.
3. Wizarr makes the accounts on the invite's servers as usual, with the same
   username, email and password:
   * **Jellyfin**: Wizarr sets the account's authentication provider to the
     LDAP plugin, so it signs in with the Authentik password. Wizarr does this
     only when Jellyfin lists the plugin's provider; otherwise the account
     keeps its Jellyfin password and Wizarr logs a warning.
   * **Audiobookshelf**: nothing is switched. Audiobookshelf's OpenID sign-in
     finds the account by its username on the first Authentik sign-in (see
     below).
   * **Aurral**: a local Aurral account with the same username and password.
     Aurral keeps that password for Subsonic apps too, so Navidrome-style
     apps sign in with the Authentik password (see below).
4. If no account can be made, Wizarr deletes the Authentik user again, so
   the invitee can retry with the same username.

This works for any mix of Jellyfin, Audiobookshelf and Aurral, or Plex plus
any of them (the Plex sign-in supplies the username and email).

When the last Wizarr account of a person goes (you delete it, their access
expires, or a user sync finds that it was removed on the media server), Wizarr
turns their Authentik user off (it does not delete it). Turning a user back on
in Wizarr turns the Authentik user back on. A turned-off Authentik user keeps
its username, so a new invite cannot reuse that name until you delete the
user in Authentik.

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

**Test Connection** in Settings → Authentik also checks that every Jellyfin
server lists the LDAP plugin's sign-in provider, and warns about any that
does not.

### Audiobookshelf

1. In Authentik, create an OAuth2/OpenID provider and an application for
   Audiobookshelf (Authentik's integration guide for Audiobookshelf lists the
   redirect URIs). Bind the application to the group Wizarr adds users to, if
   you limit who may use it.
2. In Audiobookshelf → Settings → Authentication, turn on OpenID Connect with
   that provider and set **Match existing users by** to **username**.
   Leave **Auto Register** off: Wizarr makes the accounts.
3. Test an Authentik sign-in before you turn off Audiobookshelf's password
   login.

On the first Authentik sign-in, Audiobookshelf links the account that Wizarr
made, because the usernames match.

### Aurral

Add Aurral in Wizarr like any media server (type **Aurral**) with its
address and the **API key of an Aurral admin** (in Aurral, the admin's
account settings). Wizarr uses it for Aurral's Subsonic API (connection,
music folders, now playing) and for its user API. New accounts get the
permissions set as Aurral's default permissions. Disabling a user in
Wizarr, or their access expiring, sets the Aurral account to disabled.

Aurral accounts that Wizarr makes are local accounts with the invitee's
password, which Subsonic apps use too. Two things to know:

* Wizarr sets the password when it makes the account. If the member later
  changes their Authentik password, Aurral keeps the old one until they
  change it in Aurral too.
* Aurral's OpenID sign-in does not match existing accounts by username: the
  first OpenID sign-in of a member who already has a local account makes a
  second account (for example `zoe-2`). If you turn on OpenID in Aurral,
  have members sign in with their password once and link their Authentik
  identity in their Aurral account settings first.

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
  with long lists), choose the Jellyfin server, the expiry and the wizard
  bundle (Automatic, or one of your bundles), and click Create Invites.
  Wizarr makes one single-use invite per member and lists the usernames with
  their links. To invite them to Audiobookshelf in the same go, choose a
  server under **Also invite to Audiobookshelf**: each invite then makes
  both accounts with one Authentik login. Members who are on Audiobookshelf
  already get a Jellyfin-only invite, and the result names them.
* **One at a time**: when creating an invite, select Jellyfin and/or
  Audiobookshelf (not Plex) and pick the member under **Existing member →
  Plex member**.

The invite page fills in the member's Plex username and locks it. This is
their plex.tv username (for example `owenhendricks951`), not the display name
Plex shows ("Owen Hendricks"): Wizarr stores the username when it syncs Plex
users. Their new accounts and Authentik login get that same name, and Wizarr
shows the Plex account and the new ones as one person. Because the names
match, watch-sync tools such as JellyPlex-Watched pair the accounts by
themselves: no user mapping is needed. To keep it that way, invite Plex
members to Audiobookshelf with **Existing member → Plex member** too, rather
than with a plain invite.

Managed Home users have no plex.tv username, so their Plex name is used, with
spaces and symbols turned into dots ("Owen Hendricks" becomes
`Owen.Hendricks`). If that changes the name, add a user mapping for them in
your watch-sync tool.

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

### One Authentik login per person

A member who already has an Authentik login from an earlier invite keeps it.
This works in any order: Audiobookshelf first and Jellyfin later, or the
other way round. An invite tied to such a member (as a Plex member, an
existing Jellyfin account, or under **Existing member → Has an Authentik
login**, which adds the invite's servers to the login):

* makes no second login: the new accounts share the existing one;
* gives the new accounts the login's username, even when it differs from the
  Plex username, because Jellyfin's LDAP sign-in needs the same name. Settings
  → Authentik → Plex Members marks such members; add a user mapping for them
  in JellyPlex-Watched;
* shows no email or password fields on the invite page when every new
  account signs in through Authentik (Jellyfin with "Switch Jellyfin accounts
  to LDAP login" on, Audiobookshelf). The member signs in with the password
  they already have, and nobody holding the link can change it. An invite
  that includes a server with accounts of its own (Aurral, or Jellyfin with
  the switch off) asks for a password, for the new accounts alone; the
  Authentik login keeps its password;
* turns the login back on if it was turned off.

Reusing a login for Jellyfin needs the LDAP plugin on that Jellyfin server;
without it the signup stops with an error for the admin log, so nobody gets
an account they cannot sign in to.

Wizarr finds a member's login from its own records: the member's account,
accounts linked to them as one person (Users page), the same email address,
or the same username, in that order. If two different logins match, Wizarr
reuses neither: link the right accounts on the Users page first. A plain
invite (no existing member chosen) still makes a new login and refuses a
username that Authentik already has.

### Expired invites

An invite for an existing member that expires unused no longer counts: the
member appears in the lists again, and you can make a new invite for them.

## Information-only invites

For people who have their accounts already, turn on **Information only**
under Advanced Options when you create an invite. Its link opens the wizard
steps of the selected servers (or the chosen wizard bundle) with no signup
page, and it makes no accounts and changes nothing in Authentik. Opening the
link never uses it up, so it works until it expires or you delete it. The
invite list marks these invites "Information only".
