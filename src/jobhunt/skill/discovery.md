# Finding employers from sponsor data

Use this when the user does not know which employers to list, or wants employers that have
a record of sponsoring visas. It finds candidates. **The user confirms every employer.**
Nothing goes into `companies.yaml` without their yes.

## What you need from the user
- A sponsor file they download themselves (you never fetch it): the Labor Department's
  H-1B disclosure spreadsheet for a recent fiscal year (`.xlsx`), or a USCIS H-1B Employer
  Data Hub CSV. The DOL file lists job titles, so it can be filtered; the USCIS file does
  not. If you do not know where to get it, tell them to search for "DOL OFLC performance
  data" and "USCIS H-1B Employer Data Hub" and download the latest year. Check the page
  yourself first if you can; the file layouts change.
- A few job title words that fit them (from their plan), and optionally states.

## Steps
1. `jobhunt --json discover sponsors FILE --title "software engineer" --title python --state NY`
   Repeat `--title` and `--state`. It ranks employers by how many matching certified filings
   (Labor Condition Applications, an early step before a visa petition) they have, weighting higher wage levels. This is a sort order, not a prediction. If it
   says the columns were not found, show the user the headers it listed and ask.
2. `jobhunt --json discover boards --limit 30`. It looks for each top employer's board on
   Greenhouse, Lever and Ashby (the only platforms jobhunt reads). Many sponsors use other
   systems, so many will have no board: that is normal.
3. `jobhunt --json discover show` lists what was found: employer, platform, board, how many
   jobs are open, how many match, and one job link to open.
4. **Check each one before suggesting it.** A matching name is not proof it is the same
   company, and anyone can open a board. For each candidate you want to recommend:
   - open the job link, and read what the company actually is;
   - find the company's own website and its careers page, and check that page links to
     this board (use a web search; the website is not in the sponsor file);
   - drop it if you cannot confirm it.
5. Tell the user, in plain words, which employers you confirmed and why, and which you
   dropped. Only for the ones they say yes to:
   `jobhunt --json companies add "NAME" PLATFORM BOARD --careers-page URL`
   where URL is the employer's own careers page. Then `jobhunt search sync`.

## Say these things honestly
- Past filings show a company has sponsored before. They do not promise it will sponsor this
  person, or that it has an opening for them.
- This does not check E-Verify. If the user is on a STEM OPT extension, the employer must be
  enrolled in E-Verify: they should check that for each employer they like.
- The user's school international office (DSO) or an immigration attorney decides what the
  user may do. This tool only helps them find employers.
