import { StrictMode, type ReactNode } from "react";
import { createRoot } from "react-dom/client";
import { Home } from "./home";
import { About, Fixes, Progress, SettingsPage } from "./others";
import { ProblemPage, Problems } from "./problems";
import { Link, useAddress } from "./router";
import { addStyles } from "./styles";
import { Icon, Message, type IconName } from "./ui";

type Page = { menu: IconName; name?: string; page: ReactNode };

// web/app.py answers the same addresses. One without a name is not in the menu.
const PAGES: Record<string, Page> = {
  "/": { menu: "home", name: "Home", page: <Home /> },
  "/problems": { menu: "problems", name: "Problems", page: <Problems /> },
  "/problem": { menu: "problems", page: <ProblemPage /> },
  "/fixes": { menu: "fixes", name: "Fixes", page: <Fixes /> },
  "/fix/progress": { menu: "progress", name: "Progress", page: <Progress /> },
  "/settings": { menu: "settings", name: "Settings", page: <SettingsPage /> },
  "/about": { menu: "about", name: "About", page: <About /> },
};

function App() {
  const { pathname } = useAddress();
  const here = PAGES[pathname];
  return (
    <div className="window">
      <header className="side">
        <div className="dots" aria-hidden="true">
          <i />
          <i />
          <i />
        </div>
        <Link className="brand" href="/">
          <img src="/static/mark.svg" alt="" width="52" height="52" />
          SpendSweep
        </Link>
        <nav aria-label="Pages">
          {Object.entries(PAGES).map(
            ([path, { menu, name }]) =>
              name && (
                <Link
                  key={path}
                  href={path}
                  className={`to-${menu}`}
                  aria-current={here?.menu === menu ? "page" : undefined}
                >
                  <Icon name={menu} />
                  {name}
                </Link>
              ),
          )}
        </nav>
      </header>
      <main>
        {here?.page ?? <Message title="Not found" text="There is no page at this address." />}
      </main>
    </div>
  );
}

addStyles();
const root = document.getElementById("root");
if (root) {
  createRoot(root).render(
    <StrictMode>
      <App />
    </StrictMode>,
  );
}
