# React and TypeScript for the dashboard

The dashboard was first made of HTML templates and a stylesheet. Now its pages, their look and
their buttons are React components in `dashboard/`, and Python only answers with JSON. One language
describes a page completely, and the type checker reads all of it, the look included.

- A browser can only run JavaScript, so `make setup` turns the code into one file, `app.js`. Git
  ignores that file. The Docker image contains it, but not Node.
- Only `react` and `react-dom` reach the browser. `esbuild` makes the file and `typescript` checks
  the code. Moving between pages takes 40 lines, so there is no router library.
- npm runs no install scripts (`--ignore-scripts`), because that is how most bad packages attack.
- The guards did not move. The server still checks the token, the scan and the typed ID.
- Money arrives as finished text such as `"72.84"`, so it never becomes a float in the browser.

jinja2 is no longer a dependency.
