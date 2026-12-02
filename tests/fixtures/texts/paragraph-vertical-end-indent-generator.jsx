#target photoshop

// Generate the PSD fixture beside this script in Adobe Photoshop.
(function () {
    var output = new File(File($.fileName).parent.fsName + "/paragraph-vertical-end-indent.psd");
    var document = app.documents.add(930, 200, 72, "Vertical paragraph end indent", NewDocumentMode.RGB, DocumentFill.TRANSPARENT);
    var initialLayer = document.activeLayer;

    function addText(name, x, startIndent, endIndent) {
        var layer = document.artLayers.add();
        layer.kind = LayerKind.TEXT;
        layer.name = name;
        var text = layer.textItem;
        text.kind = TextType.PARAGRAPHTEXT;
        text.direction = Direction.VERTICAL;
        text.position = [UnitValue(x, "px"), UnitValue(20, "px")];
        text.width = UnitValue(280, "px");
        text.height = UnitValue(160, "px");
        text.font = "ArialMT";
        text.size = UnitValue(24, "px");
        text.contents = "ABC DEF GHI JKL MNO PQR";

        if (startIndent || endIndent) {
            document.activeLayer = layer;
            var descriptor = new ActionDescriptor();
            var reference = new ActionReference();
            reference.putProperty(charIDToTypeID("Prpr"), stringIDToTypeID("paragraphStyle"));
            reference.putEnumerated(charIDToTypeID("TxLr"), charIDToTypeID("Ordn"), charIDToTypeID("Trgt"));
            descriptor.putReference(charIDToTypeID("null"), reference);
            // Omit textOverrideFeatureName: with it, Photoshop keeps only one of the indents.
            var paragraphStyle = new ActionDescriptor();
            if (startIndent) {
                paragraphStyle.putUnitDouble(stringIDToTypeID("startIndent"), charIDToTypeID("#Pnt"), startIndent);
            }
            if (endIndent) {
                paragraphStyle.putUnitDouble(stringIDToTypeID("endIndent"), charIDToTypeID("#Pnt"), endIndent);
            }
            descriptor.putObject(charIDToTypeID("T   "), stringIDToTypeID("paragraphStyle"), paragraphStyle);
            executeAction(charIDToTypeID("setd"), descriptor, DialogModes.NO);
        }
    }

    addText("No indent", 10, 0, 0);
    addText("End indent 40 pt", 320, 0, 40);
    addText("Start and end 40 pt", 630, 40, 40);
    initialLayer.remove();

    var options = new PhotoshopSaveOptions();
    options.layers = true;
    document.saveAs(output, options, true, Extension.LOWERCASE);
    document.close(SaveOptions.DONOTSAVECHANGES);
}());
