- **Email**: marketing mail no longer arrives as a "One-time code". A number now needs sign-in
  context — an anchor such as "verification code", the subject, or a known sender template — before
  it is presented, so a newsletter id, a coupon or a card's last four digits stays a number (seen on
  KLM, AliExpress and Google Pay mail). A link counts as a sign-in link only when the mail talks
  about signing in, so a deal alert's `manage?require_auth=1` link is not a "magic link". "New login
  from …" notices are labelled *Security alert*, not *Account recovery*. A code with no open flow
  no longer gets a second card that showed no code, had no buttons and still said "Use it" — the
  priority notice already announces the mail. Checked against 29 real code mails: every decision
  is unchanged.
