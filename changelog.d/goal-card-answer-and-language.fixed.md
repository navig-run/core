- **The goal card is now in your language, and you can answer it from Telegram.** The standing-goal
  card is in `user.language` (`/lang`): the meta line, notes, buttons, dates, footer and the
  report's headings. Before, it was English around a report the model wrote in Russian. The cycle
  prompt now asks for the report in that language. The card framework's own **Close** / **Back**
  buttons follow the language too, on every card. A goal that is waiting on you now offers
  **💬 Answer**. Your next message is given to the goal, the goal resumes, and a cycle runs with
  your answer. Before, Resume → Run now asked the same question again and paused again. Every press
  now shows a toast right away, and a cycle started from the card writes how it ended back onto
  that card. The localization guard now also reads `CardButton(...)` labels.
