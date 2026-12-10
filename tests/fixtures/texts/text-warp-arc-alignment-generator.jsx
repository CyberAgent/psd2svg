#target photoshop

// Regenerate left/right aligned arc-warped text fixtures in Photoshop 2026.
// Start from the existing +100 arc so only paragraph alignment differs.
(function () {
    var directory = new File($.fileName).parent;
    var source = new File(directory.fsName + "/text-warp-arc-h+100.psd");
    var previousDialogs = app.displayDialogs;
    var previousUnits = app.preferences.rulerUnits;
    app.displayDialogs = DialogModes.NO;
    app.preferences.rulerUnits = Units.PIXELS;

    try {
        var variants = [
            { name: "text-warp-arc-h+100-left.psd", alignment: Justification.LEFT },
            { name: "text-warp-arc-h+100-right.psd", alignment: Justification.RIGHT }
        ];
        for (var i = 0; i < variants.length; i++) {
            var document = app.open(source);
            try {
                document.layers.getByName("Grid").visible = false;
                // Leave room around both path endpoints to distinguish path
                // clipping from clipping at the document canvas.
                document.resizeCanvas(
                    UnitValue(480, "px"),
                    UnitValue(320, "px"),
                    AnchorPosition.MIDDLECENTER
                );
                var textLayer = document.layers.getByName("Lorem Ipsum");
                document.activeLayer = textLayer;
                textLayer.textItem.justification = variants[i].alignment;
                var output = new File(directory.fsName + "/" + variants[i].name);
                var options = new PhotoshopSaveOptions();
                options.layers = true;
                document.saveAs(output, options, true, Extension.LOWERCASE);
            } finally {
                document.close(SaveOptions.DONOTSAVECHANGES);
            }
        }
    } finally {
        app.preferences.rulerUnits = previousUnits;
        app.displayDialogs = previousDialogs;
    }
}());
