import Markdown, { type Components } from 'react-markdown';
import remarkGfm from 'remark-gfm';
import styles from './ReportMarkdown.module.css';

// The panel's own title is the h2, so the report's headings start one level below it.
const components: Components = {
  h1: ({ children }) => <h3>{children}</h3>,
  h2: ({ children }) => <h4>{children}</h4>,
  h3: ({ children }) => <h5>{children}</h5>,
  h4: ({ children }) => <h6>{children}</h6>,
  h5: ({ children }) => <h6>{children}</h6>,
  h6: ({ children }) => <h6>{children}</h6>,
  a: ({ href, children }) => (
    <a href={href} target="_blank" rel="noopener noreferrer">
      {children}
    </a>
  ),
};

/**
 * An answer's markdown (a report or a reply) as styled React elements, with GitHub tables,
 * strikethrough and task lists. The text quotes web pages, so raw HTML in it is dropped
 * (skipHtml) and react-markdown's default URL filter removes javascript: and other unsafe
 * link targets.
 */
export function ReportMarkdown({ text }: { text: string }) {
  return (
    <div className={styles.markdown}>
      <Markdown skipHtml remarkPlugins={[remarkGfm]} components={components}>
        {text}
      </Markdown>
    </div>
  );
}
