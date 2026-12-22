import { createElement } from "react";
import Markdown from "react-markdown";

export function AssistantReplyText({ answer }: { answer: string }) {
  return createElement("div", { className: "assistant-reply" },
    createElement(Markdown, {
      skipHtml: true,
      // Keep link labels as text and never fetch images or links from model output.
      disallowedElements: ["a", "img"],
      unwrapDisallowed: true,
      components: {
        h1: ({ children }) => createElement("h3", null, children),
        h2: ({ children }) => createElement("h3", null, children),
      },
    }, answer),
  );
}
