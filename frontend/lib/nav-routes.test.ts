import assert from "node:assert/strict"
import { existsSync, readFileSync } from "node:fs"
import test from "node:test"

const root = new URL("../", import.meta.url)
const read = (path: string) => readFileSync(new URL(path, root), "utf8")

test("every sidebar link has a page", () => {
  const nav = read("components/app-shell.tsx").match(/const NAV = \[([\s\S]*?)\]/)?.[1] ?? ""
  const hrefs = [...nav.matchAll(/href: "([^"]+)"/g)].map((match) => match[1])

  assert.ok(hrefs.includes("/data"), "NAV was not found in app-shell.tsx")
  for (const href of hrefs) {
    const page = `app${href === "/" ? "" : href}/page.tsx`
    assert.ok(existsSync(new URL(page, root)), `${href} links to a missing ${page}`)
  }
})
