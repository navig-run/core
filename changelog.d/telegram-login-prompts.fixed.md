- **`navig telegram login` and `confirm` no longer put the phone and the login code in shell history.**
  Both were required positional arguments, so the phone number and a one-time login code were captured
  by history and by every transcript that echoed the command. The phone is now asked for when omitted,
  the code is asked for with `hide_input=True`, and a non-interactive caller still gets the argument
  form with an explicit message rather than an unanswerable prompt.
