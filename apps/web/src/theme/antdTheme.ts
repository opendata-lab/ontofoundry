import { theme, type ThemeConfig } from "antd";

/** Reads one CSS custom property from the document root; "" when it is unset. */
export type TokenReader = (name: string) => string;

const readRoot: TokenReader = (name) =>
  typeof document === "undefined"
    ? ""
    : getComputedStyle(document.documentElement).getPropertyValue(name).trim();

/**
 * Ant Design derives hover and active shades from the seed colours and only
 * parses hex, rgb() and hsl(). Other notations are left out so Ant Design
 * keeps its own default for them.
 */
function color(value: string): string | undefined {
  return /^(#[0-9a-f]{3,8}|rgba?\(|hsla?\()/i.test(value) ? value : undefined;
}

/** "6px" → 6. Ant Design expects plain numbers for sizes. */
function pixels(value: string): number | undefined {
  const match = /^(-?\d+(?:\.\d+)?)px$/.exec(value);
  return match ? Number(match[1]) : undefined;
}

/** "1.5" → 1.5. Used for unitless line-height tokens. */
function scalar(value: string): number | undefined {
  const match = /^(-?\d+(?:\.\d+)?)$/.exec(value);
  return match ? Number(match[1]) : undefined;
}

function defined<T extends Record<string, unknown>>(input: T): Partial<T> {
  return Object.fromEntries(
    Object.entries(input).filter(([, value]) => value !== "" && value !== undefined),
  ) as Partial<T>;
}

/**
 * Builds the Ant Design 6 enterprise theme from the variables in styles/tokens.css,
 * keeping tokens.css as the single source of visual values. Must run after the
 * stylesheet has loaded. Unset tokens (e.g. in jsdom unit tests) are omitted so
 * Ant Design keeps its defaults.
 */
export function antdTheme(read: TokenReader = readRoot): ThemeConfig {
  const accent = color(read("--color-accent"));
  const accentHover = color(read("--color-accent-hover"));
  const accentActive = color(read("--color-accent-active"));
  const accentSoft = color(read("--color-accent-soft"));
  const accentSoftHover = color(read("--color-accent-soft-hover"));
  const accentBorder = color(read("--color-accent-border"));

  const ink = color(read("--color-ink"));
  const ink2 = color(read("--color-ink-2"));
  const inkSecondary = color(read("--color-ink-secondary"));
  const muted = color(read("--color-muted"));
  const subtle = color(read("--color-subtle"));

  const rule = color(read("--color-rule"));
  const ruleSoft = color(read("--color-rule-soft"));
  const ruleStrong = color(read("--color-rule-strong"));
  const inputHoverBorder = color(read("--color-input-hover-border"));

  const canvas = color(read("--color-canvas"));
  const rail = color(read("--color-rail"));
  const surface = color(read("--color-surface"));
  const surfaceSoft = color(read("--color-surface-soft"));
  const surfaceSubtle = color(read("--color-surface-subtle"));
  const surfaceHover = color(read("--color-surface-hover"));
  const fillSecondary = color(read("--color-fill-secondary"));
  const navHover = color(read("--color-nav-hover"));
  const tableHover = color(read("--color-table-hover"));
  const cardHeader = color(read("--color-card-header"));
  const segmentedTrack = color(read("--color-segmented-track"));

  const success = color(read("--color-success"));
  const successSoft = color(read("--color-success-soft"));
  const successBorder = color(read("--color-success-border"));
  const warning = color(read("--color-warning"));
  const warningSoft = color(read("--color-warning-soft"));
  const warningBorder = color(read("--color-warning-border"));
  const danger = color(read("--color-danger"));
  const dangerSoft = color(read("--color-danger-soft"));
  const dangerBorder = color(read("--color-danger-border"));

  const shadowPanel = read("--shadow-panel");
  const shadowElevated = read("--shadow-elevated");
  const shadowFocus = read("--shadow-focus");

  const radius2xs = pixels(read("--radius-2xs"));
  const radiusXs = pixels(read("--radius-xs"));
  const radiusSm = pixels(read("--radius-sm"));
  const radiusMd = pixels(read("--radius-md"));

  const text2xs = pixels(read("--text-2xs"));
  const textXs = pixels(read("--text-xs"));
  const textSm = pixels(read("--text-sm"));
  const textMd = pixels(read("--text-md"));
  const textBase = pixels(read("--text-base"));
  const textH1 = pixels(read("--text-h1"));
  const textH2 = pixels(read("--text-h2"));
  const textH3 = pixels(read("--text-h3"));
  const leadingTight = scalar(read("--leading-tight"));
  const leadingBase = scalar(read("--leading-base"));

  const spaceXs = pixels(read("--space-xs"));
  const spaceSm = pixels(read("--space-sm"));
  const spaceMd = pixels(read("--space-md"));

  const controlSm = pixels(read("--control-height-sm"));
  const controlMd = pixels(read("--control-height"));
  const controlLg = pixels(read("--control-height-lg"));
  const headerHeight = pixels(read("--app-header-height"));
  const cardHeaderHeight = pixels(read("--card-header-height"));
  const navItemHeight = pixels(read("--nav-item-height"));
  const cellPy = pixels(read("--table-cell-py"));
  const cellPx = pixels(read("--table-cell-px"));
  const cellPySm = pixels(read("--table-cell-py-sm"));
  const cellPxSm = pixels(read("--table-cell-px-sm"));

  const secondaryText = inkSecondary ?? muted;

  const token = defined({
    // Brand & semantic colors
    colorPrimary: accent,
    colorPrimaryHover: accentHover,
    colorPrimaryActive: accentActive,
    colorPrimaryBg: accentSoft,
    colorPrimaryBgHover: accentSoftHover,
    colorPrimaryBorder: accentBorder,
    colorInfo: accent,
    colorInfoBg: accentSoft,
    colorLink: accent,
    colorLinkHover: accentHover,
    colorSuccess: success,
    colorSuccessBg: successSoft,
    colorSuccessBorder: successBorder,
    colorWarning: warning,
    colorWarningBg: warningSoft,
    colorWarningBorder: warningBorder,
    colorError: danger,
    colorErrorBg: dangerSoft,
    colorErrorBorder: dangerBorder,

    // Neutral text hierarchy
    colorTextBase: ink,
    colorText: ink,
    colorTextHeading: ink,
    colorTextSecondary: secondaryText,
    colorTextTertiary: muted,
    colorTextDescription: muted,
    colorTextQuaternary: subtle,
    colorTextPlaceholder: subtle,

    // Surface layering
    colorBgLayout: canvas,
    colorBgContainer: surface,
    colorBgElevated: surface,
    colorFillAlter: rail,
    colorFillSecondary: fillSecondary ?? surfaceSoft,
    colorFillTertiary: surfaceSoft,
    colorFillQuaternary: surfaceSubtle,

    // Crisp 1px borders
    colorBorder: rule,
    colorBorderSecondary: ruleSoft,
    colorSplit: ruleSoft,

    // Hover & active states
    controlItemBgHover: surfaceHover,
    controlItemBgActive: accentSoft,
    controlItemBgActiveHover: accentSoftHover,

    // Typography & CJK readability
    fontFamily: read("--font-body"),
    fontFamilyCode: read("--font-mono"),
    fontSizeSM: textXs,
    fontSize: textSm,
    fontSizeLG: textBase,
    fontSizeXL: textBase,
    fontSizeHeading1: textH1 ?? textBase,
    fontSizeHeading2: textH2 ?? textBase,
    fontSizeHeading3: textH3 ?? textBase,
    fontSizeHeading4: textMd ?? textSm,
    fontSizeHeading5: textSm,
    lineHeight: leadingBase,
    lineHeightSM: leadingTight,
    lineHeightLG: leadingTight,

    // Precision radii
    borderRadiusXS: radius2xs ?? radiusXs,
    borderRadiusSM: radiusXs,
    borderRadius: radiusSm,
    borderRadiusLG: radiusMd,

    // Standard enterprise control heights
    controlHeightSM: controlSm,
    controlHeight: controlMd,
    controlHeightLG: controlLg,

    // Flat, restrained elevation
    boxShadow: shadowPanel,
    boxShadowSecondary: shadowElevated,
  });

  return {
    algorithm: [theme.defaultAlgorithm],
    token,
    components: {
      Layout: defined({
        siderBg: rail,
        headerBg: surface,
        bodyBg: canvas,
        headerHeight,
        headerPadding: spaceMd !== undefined ? `0 ${spaceMd}px` : undefined,
      }),
      Menu: defined({
        itemBg: "transparent",
        subMenuItemBg: "transparent",
        itemColor: ink2,
        itemHoverColor: ink,
        itemHoverBg: navHover,
        itemSelectedBg: surface,
        itemSelectedColor: accent,
        itemHeight: navItemHeight,
        itemBorderRadius: radiusSm,
        itemMarginInline: spaceXs,
        itemMarginBlock: 2,
        groupTitleColor: muted,
        groupTitleFontSize: text2xs,
      }),
      Table: defined({
        headerBg: rail,
        headerColor: secondaryText,
        headerSplitColor: "transparent",
        headerBorderRadius: radiusSm,
        borderColor: ruleSoft,
        rowHoverBg: tableHover,
        rowSelectedBg: accentSoft,
        rowSelectedHoverBg: accentSoftHover,
        footerBg: surface,
        fontWeightStrong: 500,
        cellFontSize: textSm,
        cellFontSizeMD: textSm,
        cellFontSizeSM: textXs,
        cellPaddingBlock: cellPy,
        cellPaddingInline: cellPx,
        cellPaddingBlockMD: cellPy,
        cellPaddingInlineMD: cellPx,
        cellPaddingBlockSM: cellPySm,
        cellPaddingInlineSM: cellPxSm,
      }),
      Card: defined({
        headerBg: cardHeader,
        headerHeight: cardHeaderHeight,
        headerFontSize: textMd ?? textSm,
        headerFontSizeSM: textXs,
        bodyPadding: spaceMd,
        borderRadiusLG: radiusMd,
      }),
      Tabs: defined({
        titleFontSize: textSm,
        titleFontSizeSM: textXs,
        titleFontSizeLG: textSm,
        horizontalItemGutter: 22,
        horizontalItemPadding: spaceXs !== undefined ? `${spaceXs}px 0` : undefined,
        horizontalMargin: "0",
        inkBarColor: accent,
        itemColor: muted,
        itemSelectedColor: accent,
        itemHoverColor: ink,
        colorBorderSecondary: "transparent",
      }),
      Button: defined({
        primaryShadow: "none",
        defaultShadow: "none",
        dangerShadow: "none",
        fontWeight: 500,
        defaultBorderColor: ruleStrong ?? rule,
        defaultColor: ink2,
        defaultBg: surface,
        defaultHoverBg: surfaceSoft,
        defaultHoverBorderColor: inputHoverBorder ?? ruleStrong,
        defaultHoverColor: ink,
        borderRadius: radiusSm,
        borderRadiusSM: radiusXs,
        borderRadiusLG: radiusSm,
        controlHeight: controlMd,
        controlHeightSM: controlSm,
        controlHeightLG: controlLg,
        contentFontSize: textSm,
        contentFontSizeSM: textXs,
        contentFontSizeLG: textSm,
        paddingInline: spaceSm,
        paddingInlineSM: spaceXs,
      }),
      Tag: defined({
        defaultBg: surfaceSoft,
        defaultColor: secondaryText,
        borderRadiusSM: radiusXs,
        fontSizeSM: textXs,
      }),
      Descriptions: defined({
        labelBg: rail,
        titleMarginBottom: spaceXs,
        itemPaddingBottom: spaceXs,
        contentColor: ink,
        fontSizeLG: textXs,
        lineHeightLG: leadingTight,
      }),
      Drawer: defined({
        footerPaddingBlock: 10,
        footerPaddingInline: 18,
      }),
      Form: defined({
        labelColor: secondaryText,
        itemMarginBottom: 14,
        verticalLabelPadding: "0 0 4px",
      }),
      Input: defined({
        borderRadius: radiusSm,
        borderRadiusSM: radiusXs,
        borderRadiusLG: radiusSm,
        controlHeight: controlMd,
        controlHeightSM: controlSm,
        controlHeightLG: controlLg,
        inputFontSize: textSm,
        inputFontSizeSM: textXs,
        inputFontSizeLG: textSm,
        paddingInline: spaceSm,
        paddingInlineSM: spaceXs,
        activeShadow: shadowFocus || undefined,
        hoverBorderColor: inputHoverBorder,
      }),
      Select: defined({
        borderRadius: radiusSm,
        borderRadiusSM: radiusXs,
        borderRadiusLG: radiusSm,
        controlHeight: controlMd,
        controlHeightSM: controlSm,
        controlHeightLG: controlLg,
        fontSize: textSm,
        optionFontSize: textSm,
        optionSelectedBg: accentSoft,
        optionActiveBg: surfaceHover,
      }),
      Segmented: defined({
        borderRadius: radiusSm,
        borderRadiusSM: radiusXs,
        controlHeight: controlSm,
        fontSize: textXs,
        trackBg: segmentedTrack ?? surfaceSoft,
        itemColor: secondaryText,
        itemHoverColor: ink,
        itemSelectedBg: surface,
        itemSelectedColor: ink,
        controlPaddingHorizontal: spaceSm,
        controlPaddingHorizontalSM: spaceXs,
      }),
      Alert: defined({
        defaultPadding: "8px 12px",
      }),
      Breadcrumb: defined({
        fontSize: textXs,
        itemColor: muted,
        lastItemColor: ink,
        separatorColor: subtle,
      }),
      Result: defined({
        titleFontSize: textBase,
        subtitleFontSize: textSm,
        extraMargin: spaceMd !== undefined ? `${spaceMd}px 0 0` : undefined,
      }),
      Progress: defined({
        defaultColor: success,
        remainingColor: rule,
        lineBorderRadius: radiusXs,
        fontSize: textXs,
      }),
    },
  };
}
