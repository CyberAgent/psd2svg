#target photoshop

// Generate the PSD fixture beside this script in Adobe Photoshop.
(function () {
    var output = new File(File($.fileName).parent.fsName + "/paragraph-vertical-start-indent.psd");
    var document = app.documents.add(240, 200, 72, "Vertical paragraph start indent", NewDocumentMode.RGB, DocumentFill.TRANSPARENT);
    var initialLayer = document.activeLayer;

    function addText(name, x, indent) {
        var layer = document.artLayers.add();
        layer.kind = LayerKind.TEXT;
        layer.name = name;
        var text = layer.textItem;
        text.kind = TextType.PARAGRAPHTEXT;
        text.direction = Direction.VERTICAL;
        text.position = [UnitValue(x, "px"), UnitValue(20, "px")];
        text.width = UnitValue(80, "px");
        text.height = UnitValue(160, "px");
        text.font = "ArialMT";
        text.size = UnitValue(24, "px");
        text.contents = "ABCD";

        if (indent) {
            document.activeLayer = layer;
            var descriptor = new ActionDescriptor();
            var reference = new ActionReference();
            reference.putProperty(charIDToTypeID("Prpr"), stringIDToTypeID("paragraphStyle"));
            reference.putEnumerated(charIDToTypeID("TxLr"), charIDToTypeID("Ordn"), charIDToTypeID("Trgt"));
            descriptor.putReference(charIDToTypeID("null"), reference);
            var paragraphStyle = new ActionDescriptor();
            // Photoshop's four-character override feature code "0003".
            paragraphStyle.putInteger(stringIDToTypeID("textOverrideFeatureName"), 808464435);
            paragraphStyle.putUnitDouble(stringIDToTypeID("startIndent"), charIDToTypeID("#Pnt"), indent);
            descriptor.putObject(charIDToTypeID("T   "), stringIDToTypeID("paragraphStyle"), paragraphStyle);
            executeAction(charIDToTypeID("setd"), descriptor, DialogModes.NO);
        }
    }

    addText("No indent", 10, 0);
    addText("Start indent 40 pt", 120, 40);
    initialLayer.remove();

    var options = new PhotoshopSaveOptions();
    options.layers = true;
    document.saveAs(output, options, true, Extension.LOWERCASE);
    document.close(SaveOptions.DONOTSAVECHANGES);
}());
