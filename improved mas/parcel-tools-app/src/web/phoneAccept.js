// Android greys out files with extensions it does not know (.prcl, .pnt) when a filter is set
export const phoneAccept = (desktopAccept) => (window.electronAPI?.isWeb ? undefined : desktopAccept);
