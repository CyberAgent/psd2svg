// Chromium drops an invalid declaration, such as an unquoted name ending in a
// number, so computed style no longer names it. Restoring it quoted lets the
// cascade decide whether it is the requested family. A presentation attribute is
// restored as a rule rather than rewritten, which would change what attribute
// selectors match; the rule ranks where the attribute does.
unset => {
    const string = String.raw`"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'`;
    const declaration = new RegExp(`(?:${string}|[^;"'])+`, 'g');
    const first = new RegExp(`^\\s*(${string}|[^,]*)`);
    const repair = value => {
        if (CSS.supports('font-family', value)) return value;
        const name = value.match(first)[1].trim();
        if (name && CSS.supports('font-family', name)) return name;
        return JSON.stringify(name.replace(/^['"]|['"]$/g, ''));
    };
    const rules = [];
    document.querySelectorAll('svg, svg *').forEach((element, index) => {
        const attribute = element.getAttribute('font-family');
        if (element.namespaceURI === 'http://www.w3.org/2000/svg'
                && attribute !== null
                && !CSS.supports('font-family', attribute)) {
            element.setAttribute('data-psd2svg-repair', index);
            rules.push(`:where([data-psd2svg-repair="${index}"])`
                + `{font-family:${repair(attribute)}}`);
        }
        const style = element.getAttribute('style');
        if (style !== null) {
            element.setAttribute('style', style.replace(declaration, part => {
                const match = part.match(
                    /^(\s*font-family\s*:\s*)([\s\S]*?)(\s*!\s*important)?\s*$/i);
                return match
                    ? match[1] + repair(match[2].trim()) + (match[3] || '')
                    : part;
            }));
        }
    });
    const sheet = document.createElement('style');
    sheet.textContent = rules.join('');
    document.head.prepend(sheet);
    document.body.style.setProperty('font-family', unset, 'important');
}
