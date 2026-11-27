package apk

import (
	"image"
	"image/draw"
	"regexp"
	"strings"

	"github.com/chenhuifeng/androidbinary/v2"
	xdraw "golang.org/x/image/draw"
)

var (
	adaptiveDrawableAttrRe = regexp.MustCompile(`drawable="([^"]+)"`)
)

func (k *Apk) loadAdaptiveIcon(content string, resConfig *androidbinary.ResTableConfig, target renderSize) (image.Image, string, error) {
	if !target.valid() {
		target = sizeIcon
	}
	w, h := target.width, target.height
	canvas := image.NewRGBA(image.Rect(0, 0, w, h))

	if bg, ok := extractAdaptiveLayer(content, "background"); ok {
		if img, err := k.loadAdaptiveLayer(bg, resConfig, target); err == nil && img != nil {
			draw.Draw(canvas, canvas.Bounds(), fitImageRect(img, w, h), image.Point{}, draw.Over)
		}
	}

	fg, ok := extractAdaptiveLayer(content, "foreground")
	if !ok {
		return nil, "", newError("adaptive-icon has no foreground drawable")
	}
	img, err := k.loadAdaptiveLayer(fg, resConfig, target)
	if err != nil {
		return nil, "", err
	}
	if img != nil {
		draw.Draw(canvas, canvas.Bounds(), fitImageRect(img, w, h), image.Point{}, draw.Over)
	}
	return canvas, "", nil
}

type adaptiveLayer struct {
	drawableRef string // android:drawable="@..."
	innerXML    string // inline child drawable XML
}

func extractAdaptiveLayer(content, tag string) (adaptiveLayer, bool) {
	openRe := regexp.MustCompile(`(?s)<` + tag + `\b([^>]*)>`)
	m := openRe.FindStringSubmatchIndex(content)
	if m == nil {
		return adaptiveLayer{}, false
	}
	attrs := content[m[2]:m[3]]
	openEnd := m[1]

	if dm := adaptiveDrawableAttrRe.FindStringSubmatch(attrs); len(dm) >= 2 {
		return adaptiveLayer{drawableRef: dm[1]}, true
	}

	// Self-closing tag with no drawable attribute.
	if strings.Contains(content[m[0]:openEnd], "/>") {
		return adaptiveLayer{}, false
	}

	closeTag := "</" + tag + ">"
	closeIdx := strings.Index(content[openEnd:], closeTag)
	if closeIdx < 0 {
		return adaptiveLayer{}, false
	}
	inner := strings.TrimSpace(content[openEnd : openEnd+closeIdx])
	if inner == "" {
		return adaptiveLayer{}, false
	}
	return adaptiveLayer{innerXML: inner}, true
}

func (k *Apk) loadAdaptiveLayer(layer adaptiveLayer, resConfig *androidbinary.ResTableConfig, target renderSize) (image.Image, error) {
	if layer.drawableRef != "" {
		path, err := k.resolveResPath(layer.drawableRef, resConfig)
		if err != nil {
			return nil, err
		}
		img, _, err := k.loadDrawable(path, resConfig, target)
		return img, err
	}
	if layer.innerXML != "" {
		img, _, err := k.loadDrawableXML(layer.innerXML, resConfig, target)
		return img, err
	}
	return nil, newError("adaptive-icon layer is empty")
}

func fitImageRect(src image.Image, w, h int) image.Image {
	b := src.Bounds()
	if b.Dx() == w && b.Dy() == h {
		return src
	}
	dst := image.NewRGBA(image.Rect(0, 0, w, h))
	xdraw.CatmullRom.Scale(dst, dst.Bounds(), src, b, draw.Over, nil)
	return dst
}
