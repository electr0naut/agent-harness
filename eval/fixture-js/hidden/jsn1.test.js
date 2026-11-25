import { describe, expect, test } from "vitest";
import { slugify } from "../src/slug.js";

describe("JSN-1 slugify", () => {
  test("lowercases and hyphenates", () => {
    expect(slugify("Hello World")).toBe("hello-world");
  });
  test("collapses separators", () => {
    expect(slugify("a  b__c!!d")).toBe("a-b-c-d");
  });
  test("trims separators", () => {
    expect(slugify("  --Hi--  ")).toBe("hi");
  });
  test("rejects non-strings", () => {
    expect(() => slugify(5)).toThrow(TypeError);
  });
});
