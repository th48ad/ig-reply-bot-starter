# Meta App Review notes

**You probably don't need this.** If the bot runs only for the Instagram account of the
business that owns the Meta app, Standard Access is enough: comment replies, insights and
DMs to any commenter all work without App Review.

You need App Review (Advanced Access) only if the app will serve Instagram accounts that
don't belong to the app's business, e.g. if you run this bot for clients.

## If you do submit

Permissions to request (all from the Instagram API with Instagram Login):

| Permission | Used for |
|---|---|
| `instagram_business_basic` | Account info, the list of posts, captions (keyword detection) |
| `instagram_business_manage_comments` | Reading comments via webhooks, public replies, deleting abusive comments |
| `instagram_business_manage_messages` | The comment-to-DM conversation |
| `instagram_business_manage_insights` | The Insights page and follower chart |

What reviewers usually want:

- **A screencast per permission** showing the feature end to end: a comment arriving, the
  public reply, the DM conversation, the Insights page. Narrate or caption what's happening.
- **A test login.** Add a password user to `AUTH_USERS` and list it in `REVIEWER_USERS`:
  it is read-only, sees only the Dashboard (keyword replies), Content, Keyword Rules and
  Settings (just the Connect Instagram card), and cannot change anything. Optionally set
  `REVIEWER_REPLIES_SINCE` to hide replies from before a given time.
- **A privacy policy URL** that describes what the bot stores (comments it handled, activity
  logs, webhook payloads), how long (`RETENTION_DAYS`), and how to request deletion.
- **Data deletion:** give Meta `https://<your-host>/data-deletion` as the data deletion
  instructions URL, or `https://<your-host>/meta/data-deletion` as the data deletion
  callback URL.
- **Business verification** of the business that owns the app.

Keep the submission notes concrete: which screen shows which permission, and the steps to
reproduce it with the test login.
