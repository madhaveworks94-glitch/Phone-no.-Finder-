# Phone Finder

A one-page web app that finds published business phone numbers from a trademark and address.

## Deploy
Import this repository in Vercel, leave the framework as **Other**, and deploy.

## Use
1. Enter a Claude, OpenAI or Gemini API key (never save it in this repository).
2. Choose an Excel or CSV file, or type one business into the two boxes.
3. Tap **Find numbers**, then **Download results**.

## Your file
Excel (.xlsx, .xls; first sheet only) and CSV files work, with any column names. The AI finds the name and address columns, and sends the first few rows to your AI service to do it.

Check each number against its source before calling. Web searches and AI text are charged to your API account.
