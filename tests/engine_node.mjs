// engine/engine.js v Node nad exportovanými daty (site/): soubory se čtou z disku místo fetch.
import { readFile } from "node:fs/promises";
import { join } from "node:path";
import * as E from "../engine/engine.js";

export function engineFor(siteDir) {
  E.configure({ data: "data/", fetch: async (url) => new Response(await readFile(join(siteDir, String(url).split("?")[0]))) });
  return { ...E, ...E.internals };
}
