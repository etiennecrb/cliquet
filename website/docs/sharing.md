---
icon: lucide/users
description: "Share an app with the people you work with, each with a role that says what they may see and do."
---

# Roles and sharing

An app is private until you share it. Each person you share it with gets a role, which says what they may see and do in the app.

<picture class="cq-diagram"><source media="(max-width: 40em)" srcset="/docs/assets/diagrams/roles-tall.svg"><img src="/docs/assets/diagrams/roles.svg" alt="The meeting rooms app and its roles: the owner can do everything and shares the app, members book rooms and move their own bookings, a routine uses a token for this app as a member, and everyone else can't open the app."></picture>

## Roles

A *role* is a name for what someone may do in an app, such as `admin` or `member`. The app says which roles may use each of its actions, queries and screens. In the meeting rooms:

| | `member` | `admin` |
| --- | :---: | :---: |
| See the rooms, the bookings and the closing days | :lucide-check: | :lucide-check: |
| Book a room, and move or cancel your own bookings | :lucide-check: | :lucide-check: |
| Move or cancel anyone's booking | | :lucide-check: |
| Add or change a room, and set closing days | | :lucide-check: |

Someone with the `member` role gets only what `member` may use. Their assistant doesn't even see the rest. Cliquet checks the role before the app runs.

Roles decide who may ask for a change. The app's [rules](guides/architecture.md#the-parts-of-an-app) decide which changes are kept, whoever asks, the owner included.

An app can also have no roles. Then everyone who can open it may use all of it, and the console calls them members.

## The owner

The person who built the app is its owner. The owner holds every role, and is the only one who can:

- share the app, and remove people from it;
- see every change in the [history](history.md), with what it did to the data, and undo any of them;
- read the full text of an [error](guides/architecture.md#errors);
- publish a new version, or restore an earlier one;
- [download](guides/account.md#download-an-app) the app.

A role that you give to someone else, even one named `admin` or `owner`, gives them what that role may use, but doesn't make them the owner.

## Share an app

=== "In the console"

    <div class="steps" markdown>

    1. **Open the app's Sharing tab.**

        In the console, click the app under **Your apps**, then **Sharing**.

    2. **Enter the person's email and choose a role.**

        Next to each role, the form says what it may use, such as "3 actions, 4 queries, 3 screens".

    3. **Click Share.**

        To give someone a second role, share again with the same email and the other role.

    </div>

=== "With an assistant"

    Ask your assistant, at your MCP server URL:

    > Share the meeting rooms with sam@example.com as a member.

    Your assistant shares an app only when you ask it to. It can share only an app you published.

You share an app only once your email is verified, as [Verify your email](index.md#verify-your-email) says.

![The Sharing tab of the meeting rooms app: the form to share it, and the people it is shared with](assets/screens/console-sharing-light.webp#only-light){ .cq-shot }
![The Sharing tab of the meeting rooms app: the form to share it, and the people it is shared with](assets/screens/console-sharing-dark.webp#only-dark){ .cq-shot }

!!! tip "Tell them yourself"
    Cliquet sends no email. Send the person the app's link, such as `https://app.cliquet.dev/apps/<your login>/<app>`, and tell them which email you used.

## Accept a share

The person signs in at [app.cliquet.dev](https://app.cliquet.dev), or connects their assistant, with the email you used, and chooses a login the first time. Once their email is verified, the share waits for them to accept it. Until then it waits for the email, as [Verify your email](index.md#verify-your-email) says.

=== "In the console"

    The share waits on one line at the top of the **Apps** page: who shared which app with you, and your role. Click **Accept**, or **Decline**. The app's link, if you received one, offers the same choice.

    ![The Apps page in the console, with a share from someone else waiting at the top, beside Accept and Decline](assets/screens/console-apps-light.webp#only-light){ .cq-shot }
    ![The Apps page in the console, with a share from someone else waiting at the top, beside Accept and Decline](assets/screens/console-apps-dark.webp#only-dark){ .cq-shot }

=== "With an assistant"

    Ask your assistant:

    > Which Cliquet apps are waiting for me? Accept the meeting rooms.

    Or ask it to decline one. Your assistant accepts or declines a share only when you ask it to.

Until a share is accepted, the person sees only the app's name, its owner's login and the role, and their assistant can't open the app. Nobody can slip an app into your conversations: accept a share only from someone you know, when you expect it.

## A member's view

Once they accept, the app appears under **Shared with you** in their console. They can:

- open its screens for their role. With several roles, the **As** menu switches between them;
- add those screens to their phone's home screen, as the owner does: see [Add it to your home screen](create-and-publish.md#add-it-to-your-home-screen);
- use it from their own assistant, at their own MCP server URL. They ask for the app by name.

Members see your login, never your email. Their assistant acts as them, with their roles.

## Groups

A *group* is a few people who share apps, such as the office's team. An app shared with a group reaches each of its members, now and later, without a share for each person.

### Make a group

If your account can build apps, you can make a group.

<div class="steps" markdown>

1. **Open the Groups tab.**

    In the console, click **Settings**, then **Groups**.

2. **Type a name and click Make a group.**

    A group's name follows the rules of a login, and no person or other group may have it. You are its first manager.

3. **Invite people.**

    On the group's page, enter someone's email under **Invite someone** and click **Invite**. As with a share, Cliquet sends no email, and the group says the same whether or not the email has an account yet.

</div>

### Accept a group

An invitation waits at the top of the **Apps** page, and on the **Groups** page, with who invited you. Click **Accept**, or **Decline**. Until you accept, the group gives you nothing.

You accept a group once. From then on, each app shared with it reaches you, the ones shared before you joined and those shared later, under **Shared with you**. The **Apps** page says which group an app comes through, such as "through office". An app shared with you and with your group says both.

### Share an app with a group

On the app's **Sharing** tab, choose one of your groups and a role under **Share with a group**, then click **Share**. Each member gets that role.

Only a member of the group may share with it, and only their own apps. The group's page lists every app shared with it, with its role.

### What members see

Members see the group's name, its managers and each other's logins, never their emails. Only managers see who is invited, by the email they were invited with.

### Managers

A group's managers invite people and remove them, cancel an invitation, and make another member a manager or no longer one. They can also delete the group: type its name and click **Delete group**. The apps stay their owners', and are no longer shared with it.

If the last manager leaves, the member who joined first becomes one. A group with nobody left is deleted. A group holds at most 100 people, those invited included, and you can be in at most 20 groups.

### Leave a group

On the group's page, click **Leave**. From then on, its apps no longer reach you through it, your own apps are no longer shared with it, and your tokens limited to it are revoked. A manager who removes you does the same.

### Ask your assistant

Your assistant can do the same for you, only when you ask: "Share the meeting rooms with the office as member", "Accept the office group" or "Leave the office group". It can't make a group or choose who is in it: that stays on the group's page.

## Access

The Sharing tab lists everyone under **People**, with where each share stands:

| Status | Meaning |
| --- | --- |
| **Member** | They accepted the share. |
| **Hasn't accepted** | The share waits for them to sign in with that email and accept it. |

Each row is one role of one person. A group is one row under **Share with a group**, whoever is in it, and its members aren't listed under **People**.

To take a role away, click **Remove** on its row, and confirm. Or ask your assistant, such as "Take the meeting rooms back from sam", which takes every role of theirs unless you name one. They lose it at once. Their past changes stay in the history.

Someone may hold a role both through a share of their own and through a group. Each gives it alone: remove one, and they keep the role through the other.

To change a member's role, share the new role with their email. Once they accept it, click **Remove** on the old role's row, or ask your assistant to revoke the old role only, such as "Revoke sam's admin role in the meeting rooms". Until they accept, they keep the old role.

## Access for routines

Sharing is for people. To let a task that runs on its own use the app, such as a weekly booking for the team's planning, make an [API token](agents.md#api-tokens) limited to the app and one of your roles in it.

Every run of a routine uses the same token. When runs, or a routine and a person's assistant, may work on the same thing at once, the app can let them [claim](run-agents.md#claims) it first. To have the app call a routine when there is work for it, rather than the routine checking, give it a [webhook](run-agents.md#webhooks).
