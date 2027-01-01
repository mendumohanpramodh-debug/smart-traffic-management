import { describe, it } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import vm from "node:vm";

const TEST_DIR =
  import.meta.dirname ?? path.dirname(new URL(import.meta.url).pathname);
const REPO_ROOT = path.resolve(TEST_DIR, "..", "..");
const STATIC_DIR = path.join(REPO_ROOT, "dashboard", "static");
const TEMPLATES_DIR = path.join(REPO_ROOT, "dashboard", "templates");

/**
 * Recursively collect all files with the given extension under `dir`.
 * Returns sorted absolute file paths.
 */
function findFilesByExt(dir, ext) {
  const results = [];
  if (!fs.existsSync(dir)) {
    return results;
  }
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const fullPath = path.join(dir, entry.name);
    if (entry.isDirectory()) {
      results.push(...findFilesByExt(fullPath, ext));
    } else if (entry.isFile() && entry.name.endsWith(ext)) {
      results.push(fullPath);
    }
  }
  return results.sort();
}

function relPath(filePath) {
  return path.relative(REPO_ROOT, filePath);
}

/**
 * Strip CSS comments and quoted string literals in a single pass so brace
 * counting ignores braces inside comments or string values.
 */
function stripCssCommentsAndStrings(css) {
  return css.replace(
    /\/\*[\s\S]*?\*\/|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'/g,
    ""
  );
}

describe("Frontend JavaScript assets (dashboard/static/**/*.js)", () => {
  const jsFiles = findFilesByExt(STATIC_DIR, ".js");

  it("discovers at least one JavaScript file under dashboard/static/", () => {
    assert.ok(
      jsFiles.length > 0,
      `Expected at least one .js file under ${relPath(STATIC_DIR)}`
    );
  });

  for (const filePath of jsFiles) {
    const file = relPath(filePath);
    const source = fs.readFileSync(filePath, "utf8");

    it(`${file} has valid JavaScript syntax`, () => {
      assert.doesNotThrow(
        () => new vm.Script(source, { filename: file }),
        `${file} failed JavaScript syntax validation`
      );
    });

    it(`${file} complies with strict CSP (no external CDNs, eval, new Function, or document.write)`, () => {
      const cdnMatch = source.match(/(?:unpkg|jsdelivr|cdnjs|googleapis)/i);
      assert.equal(
        cdnMatch,
        null,
        `${file} references a disallowed external CDN host: ${cdnMatch?.[0]}`
      );

      assert.equal(
        /\beval\s*\(/.test(source),
        false,
        `${file} must not call eval()`
      );

      assert.equal(
        /\bnew\s+Function\s*\(/.test(source),
        false,
        `${file} must not call new Function()`
      );

      assert.equal(
        /\bdocument\.write\s*\(/.test(source),
        false,
        `${file} must not call document.write()`
      );
    });
  }
});

describe("Frontend HTML templates (dashboard/templates/**/*.html)", () => {
  const htmlFiles = findFilesByExt(TEMPLATES_DIR, ".html");

  it("discovers at least one HTML template under dashboard/templates/", () => {
    assert.ok(
      htmlFiles.length > 0,
      `Expected at least one .html file under ${relPath(TEMPLATES_DIR)}`
    );
  });

  for (const filePath of htmlFiles) {
    const file = relPath(filePath);
    const html = fs.readFileSync(filePath, "utf8");

    it(`${file} has no inline <script> blocks with executable body`, () => {
      const openTags = html.match(/<script\b[^>]*>/gi) ?? [];
      const closeTags = html.match(/<\/script\s*>/gi) ?? [];
      assert.equal(
        openTags.length,
        closeTags.length,
        `${file} has mismatched <script> opening/closing tags`
      );

      const scriptRegex = /<script\b([^>]*)>([\s\S]*?)<\/script\s*>/gi;
      let match;
      while ((match = scriptRegex.exec(html)) !== null) {
        const attrs = match[1];
        const body = match[2].trim();
        assert.equal(
          body,
          "",
          `${file} contains an inline <script> block with executable body`
        );
        assert.ok(
          /\bsrc\s*=/i.test(attrs),
          `${file} contains a <script> tag without a src attribute`
        );
      }
    });

    it(`${file} has no inline event handler attributes (onclick, onload, onerror, etc.)`, () => {
      const tagRegex = /<[a-z][a-z0-9-]*\b((?:[^>"']|"[^"]*"|'[^']*')*)>/gi;
      let match;
      while ((match = tagRegex.exec(html)) !== null) {
        const attrs = match[1];
        const handlerMatch = attrs.match(/\son[a-z]+\s*=/i);
        assert.equal(
          handlerMatch,
          null,
          `${file} contains an inline event handler attribute: ${handlerMatch?.[0]?.trim()}`
        );
      }
    });

    it(`${file} has no external CDN <script src="http..."> or <link href="http..."> tags`, () => {
      const extScript = html.match(
        /<script\b[^>]*\bsrc\s*=\s*["']?\s*(?:https?:)?\/\//i
      );
      assert.equal(
        extScript,
        null,
        `${file} loads an external script: ${extScript?.[0]}`
      );

      const extLink = html.match(
        /<link\b[^>]*\bhref\s*=\s*["']?\s*(?:https?:)?\/\//i
      );
      assert.equal(
        extLink,
        null,
        `${file} loads an external stylesheet/link: ${extLink?.[0]}`
      );
    });
  }
});

describe("Frontend CSS assets (dashboard/static/**/*.css)", () => {
  const cssFiles = findFilesByExt(STATIC_DIR, ".css");

  it("discovers at least one CSS file under dashboard/static/", () => {
    assert.ok(
      cssFiles.length > 0,
      `Expected at least one .css file under ${relPath(STATIC_DIR)}`
    );
  });

  for (const filePath of cssFiles) {
    const file = relPath(filePath);
    const css = fs.readFileSync(filePath, "utf8");

    it(`${file} has balanced curly braces`, () => {
      const stripped = stripCssCommentsAndStrings(css);
      let depth = 0;
      for (const ch of stripped) {
        if (ch === "{") {
          depth += 1;
        } else if (ch === "}") {
          depth -= 1;
          assert.ok(
            depth >= 0,
            `${file} has an unexpected closing brace '}'`
          );
        }
      }
      assert.equal(
        depth,
        0,
        `${file} has ${depth} unclosed opening brace(s) '{'`
      );
    });

    it(`${file} has no external @import url(http...) directives`, () => {
      const extImport = css.match(
        /@import\s+(?:url\(\s*)?["']?\s*(?:https?:)?\/\//i
      );
      assert.equal(
        extImport,
        null,
        `${file} contains an external @import directive: ${extImport?.[0]}`
      );
    });
  }
});
