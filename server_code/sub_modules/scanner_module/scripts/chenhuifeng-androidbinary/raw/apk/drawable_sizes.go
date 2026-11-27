package apk

// renderSize is the display size for extracted icons and banners.
// Raster PNG/WebP and vector/XML drawables are scaled to this size.
type renderSize struct {
	width, height int
}

func (s renderSize) valid() bool {
	return s.width > 0 && s.height > 0
}

var (
	sizeIcon   = renderSize{width: 192, height: 192}
	sizeBanner = renderSize{width: 320, height: 180}
)
