const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const template = fs.readFileSync('templates/pickup.html', 'utf8');
const script = [...template.matchAll(/<script>([\s\S]*?)<\/script>/g)].at(-1)[1];
const points = [
    {id: 1, name: 'Birinchi', address: 'A', working_hours: '9-18', latitude: 41, longitude: 69},
    {id: 2, name: 'Ikkinchi', address: 'B', working_hours: '9-18', latitude: 42, longitude: 70},
];

function page(storage = new Map()) {
    let selections = 0;
    const markers = [];
    const mapCenters = [];
    const handlers = {};
    const checkout = {hidden: true};
    const selectedId = {value: ''};
    const selectedName = {textContent: ''};
    const selectedLatitude = {value: ''};
    const selectedLongitude = {value: ''};
    const selectedCoordinates = {textContent: ''};
    const buttons = points.map(point => ({
        dataset: {selectPoint: String(point.id)},
        label: {textContent: 'Tanlash'},
        handlers: {},
        classList: {toggle() {}},
        querySelector() { return this.label; },
        addEventListener(name, fn) { this.handlers[name] = fn; },
    }));
    const cards = points.map(point => ({
        dataset: {pointCard: String(point.id)},
        handlers: {},
        classList: {toggle() {}},
        addEventListener(name, fn) { this.handlers[name] = fn; },
        scrollIntoView() {},
    }));
    const mapElement = {querySelector() { return {remove() {}}; }};
    const lookup = {
        '[data-selected-point-id]': selectedId,
        '[data-selected-point]': selectedName,
        '[data-selected-latitude]': selectedLatitude,
        '[data-selected-longitude]': selectedLongitude,
        '[data-selected-coordinates]': selectedCoordinates,
        '[data-selected-checkout-form]': checkout,
    };
    class Placemark {
        constructor(coordinates, properties) {
            this.values = {...properties};
            this.properties = {set: (key, value) => { this.values[key] = value; }};
            this.balloon = {open: () => { this.opened = true; }};
            this.geometry = {setCoordinates() {}, getCoordinates: () => coordinates};
            this.options = {set() {}};
            this.events = {add: (name, fn) => { this['on' + name] = fn; }};
            if (properties.balloonContentBody) markers.push(this);
        }
    }
    const ymaps = {
        ready: fn => fn(),
        Map: class {
            constructor() {
                this.geoObjects = {add() {}};
                this.controls = {add() {}};
                this.events = {add() {}};
            }
            setCenter(coords) { mapCenters.push(coords); }
        },
        Placemark,
        templateLayoutFactory: {createClass: () => ({})},
        control: {SearchControl: class {
            constructor() { this.events = {add() {}}; }
        }},
        geocode: () => Promise.resolve({geoObjects: {get: () => null}}),
    };
    const document = {
        getElementById: id => id === 'pickup-map' ? mapElement :
            id === 'delivery-points-data' ? {textContent: JSON.stringify(points)} : null,
        querySelector: selector => selector.startsWith('[data-point-card="') ?
            cards.find(card => selector.includes(`="${card.dataset.pointCard}"`)) : lookup[selector],
        querySelectorAll: selector => selector === '[data-select-point]' ? buttons :
            selector === '[data-point-card]' ? cards : [],
        addEventListener: (name, fn) => { handlers[name] = fn; },
    };
    vm.runInNewContext(script, {
        document, window: {ymaps}, console,
        localStorage: {setItem: (key, value) => { selections++; storage.set(key, value); },
            getItem: key => storage.get(key) || null, removeItem: key => storage.delete(key)},
    });
    return {markers, mapCenters, handlers, checkout, selectedId, selectedName, buttons, cards, storage,
        selectionCount: () => selections};
}

test('viewing cards and markers does not select; either button selects and reload restores', () => {
    const ui = page();
    assert.equal(ui.selectedId.value, '');
    assert.equal(ui.checkout.hidden, true);
    ui.cards[0].handlers.click({target: {closest: () => null}});
    assert.equal(ui.markers[0].opened, true);
    assert.equal(ui.mapCenters.length, 1);
    assert.equal(ui.selectedId.value, '');
    ui.markers[1].onclick();
    assert.equal(ui.markers[1].opened, true);
    assert.equal(ui.selectedId.value, '');

    ui.buttons[0].handlers.click({stopPropagation() {}});
    assert.equal(ui.selectedId.value, '1');
    assert.equal(ui.checkout.hidden, false);
    assert.equal(ui.buttons[0].label.textContent, 'Tanlangan');
    assert.match(ui.markers[0].values.balloonContentBody, />Tanlangan<\/button>/);
    ui.markers[1].onclick();
    assert.equal(ui.selectedId.value, '1');
    assert.equal(ui.buttons[1].label.textContent, 'Tanlash');

    ui.handlers.click({target: {closest: () => ({dataset: {popupSelectPoint: '2'}})}, stopPropagation() {}});
    ui.markers[1].onclick(); // A marker click following the popup click must only view it.
    assert.equal(ui.selectionCount(), 2);
    assert.equal(ui.selectedId.value, '2');
    assert.equal(ui.selectedName.textContent, 'Ikkinchi tanlandi');
    assert.equal(ui.buttons[0].label.textContent, 'Tanlash');
    assert.equal(ui.buttons[1].label.textContent, 'Tanlangan');
    assert.match(ui.markers[0].values.balloonContentBody, />Tanlash<\/button>/);
    assert.match(ui.markers[1].values.balloonContentBody, />Tanlangan<\/button>/);

    const restored = page(ui.storage);
    assert.equal(restored.selectedId.value, '2');
    assert.equal(restored.selectedName.textContent, 'Ikkinchi tanlandi');
    assert.equal(restored.checkout.hidden, false);
    assert.equal(restored.buttons[1].label.textContent, 'Tanlangan');
});
