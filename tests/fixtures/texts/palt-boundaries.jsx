// Photoshop 27.11.0. Set one pair per layer to manual kerning of zero.
(function () {
    var s = stringIDToTypeID;
    function pt(value) { return UnitValue(value, "pt"); }
    var cases = [["２１２１", 0], ["２１２１", 1], ["２１２１", 2],
                 ["しいうえ", 2], ["，．２１", 1], [",.21", 1],
                 ["，．２１", 0], ["木『テスト』", 0], ["。あ、い。", 2],
                 ["木！１２木", 0], ["木？１２木", 0], ["「特価」１２", 1],
                 ["ＡＢＣ１２", 2], ["ａｂｃｄｅ", 1], ["木％１２木", 0]];
    var doc = app.documents.add(pt(240), pt(50 * cases.length), 72, "palt-boundaries",
                                NewDocumentMode.RGB, DocumentFill.WHITE);
    try {
        for (var i = 0; i < cases.length; ++i) {
            var layer = doc.artLayers.add();
            layer.kind = LayerKind.TEXT;
            var text = layer.textItem;
            text.kind = TextType.POINTTEXT;
            text.position = [pt(20), pt(40 + 50 * i)];
            text.font = "NotoSansCJKjp-Regular";
            text.size = pt(32);
            text.justification = Justification.LEFT;
            text.tracking = 0;
            text.horizontalScale = text.verticalScale = 100;
            text.contents = cases[i][0];
            text.autoKerning = AutoKernType.METRICS;
            var black = new SolidColor();
            black.rgb.hexValue = "000000";
            text.color = black;

            var ref = new ActionReference();
            ref.putEnumerated(s("textLayer"), s("ordinal"), s("targetEnum"));
            var desc = executeActionGet(ref).getObjectValue(s("textKey"));
            var ranges = new ActionList();
            var pair = new ActionDescriptor();
            pair.putInteger(s("from"), cases[i][1]);
            pair.putInteger(s("to"), cases[i][1] + 1);
            pair.putInteger(s("kerning"), 0);
            ranges.putObject(s("kerningRange"), pair);
            desc.putList(s("kerningRange"), ranges);
            var action = new ActionDescriptor();
            action.putReference(s("null"), ref);
            action.putObject(s("to"), s("textLayer"), desc);
            executeAction(s("set"), action, DialogModes.NO);
            layer.name = cases[i][0] + " pair " + (cases[i][1] + 1);
        }
        var options = new PhotoshopSaveOptions();
        options.layers = true;
        options.embedColorProfile = false;
        doc.saveAs(new File(File($.fileName).parent + "/palt-boundaries.psd"), options, true);
    } finally {
        doc.close(SaveOptions.DONOTSAVECHANGES);
    }
})();
