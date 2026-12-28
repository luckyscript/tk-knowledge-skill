import { QuartzConfig } from "./quartz/cfg"
import * as Plugin from "./quartz/plugins"

/**
 * Quartz 4 Configuration for tombkeeper 23-Year Distilled Knowledge Base
 *
 * Deployed to Cloudflare Pages (root: site, build: npm run pages:build, output: public).
 */
const config: QuartzConfig = {
  configuration: {
    pageTitle: "TK 知识库",
    pageTitleSuffix: " · tombkeeper 23年蒸馏",
    enableSPA: true,
    enablePopovers: true,
    analytics: null,
    locale: "zh-CN",
    baseUrl: "tk-wiki.rainonpiano.com",
    ignorePatterns: ["private", "templates", ".obsidian"],
    defaultDateType: "modified",
    theme: {
      fontOrigin: "googleFonts",
      cdnCaching: true,
      typography: {
        header: "Noto Serif SC",
        body: "Inter",
        code: "JetBrains Mono",
      },
      colors: {
        lightMode: {
          light: "#fbfaf7",
          lightgray: "#e6e2da",
          gray: "#b0a99c",
          darkgray: "#3f3b35",
          dark: "#1f1c18",
          secondary: "#244c5a",
          tertiary: "#5c8d89",
          highlight: "rgba(36, 76, 90, 0.10)",
          textHighlight: "#f6e05e88",
        },
        darkMode: {
          light: "#14171a",
          lightgray: "#2a3036",
          gray: "#606a73",
          darkgray: "#d6dbe0",
          dark: "#f1f4f7",
          secondary: "#6fb3c9",
          tertiary: "#7bbfb5",
          highlight: "rgba(111, 179, 201, 0.14)",
          textHighlight: "#b3aa0288",
        },
      },
    },
  },
  plugins: {
    transformers: [
      Plugin.FrontMatter(),
      Plugin.CreatedModifiedDate({
        priority: ["frontmatter", "filesystem"],
      }),
      Plugin.SyntaxHighlighting({
        theme: {
          light: "github-light",
          dark: "github-dark",
        },
        keepBackground: false,
      }),
      Plugin.ObsidianFlavoredMarkdown({ enableInHtmlEmbed: false }),
      Plugin.GitHubFlavoredMarkdown(),
      Plugin.TableOfContents(),
      Plugin.CrawlLinks({ markdownLinkResolution: "absolute" }),
      Plugin.Description(),
      Plugin.Latex({ renderEngine: "katex" }),
    ],
    filters: [Plugin.RemoveDrafts()],
    emitters: [
      Plugin.AliasRedirects(),
      Plugin.ComponentResources(),
      Plugin.ContentPage(),
      Plugin.FolderPage(),
      Plugin.TagPage(),
      Plugin.ContentIndex({
        enableSiteMap: false,
        enableRSS: false,
      }),
      Plugin.Assets(),
      Plugin.Static(),
      Plugin.Favicon(),
      Plugin.NotFoundPage(),
    ],
  },
}

export default config
