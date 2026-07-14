'use strict';

// homebridge-solar-pvs/index.js
// Homebridge plugin that exposes SunPower PVS5 data to Apple HomeKit
//
// Accessories created:
//   - Solar Output        : Light Sensor  (lux = kW × 1000 = watts)
//   - Accumulated Energy  : Light Sensor  (lux = kWh)
//   - System Voltage      : Light Sensor  (lux = volts)
//   - Panel Alert         : Motion Sensor (triggered when active alerts exist)
//   - Panel 1-15 Temp     : Temperature Sensors

const http = require('http');

let PlatformAccessory, Characteristic, Service, UUIDGen;

const PLUGIN_NAME    = 'homebridge-solar-pvs';
const PLATFORM_NAME  = 'SolarPVS';
const POLL_INTERVAL  = 120000; // 2 minutes

module.exports = (homebridge) => {
  PlatformAccessory = homebridge.platformAccessory;
  Characteristic    = homebridge.hap.Characteristic;
  Service           = homebridge.hap.Service;
  UUIDGen           = homebridge.hap.uuid;
  homebridge.registerPlatform(PLUGIN_NAME, PLATFORM_NAME, SolarPlatform, true);
};

// ── HTTP helper ───────────────────────────────────────────────────────────────

function fetchJSON(url) {
  return new Promise((resolve, reject) => {
    const req = http.get(url, { timeout: 15000 }, (res) => {
      let data = '';
      res.on('data', chunk => data += chunk);
      res.on('end', () => {
        try { resolve(JSON.parse(data)); }
        catch (e) { reject(e); }
      });
    });
    req.on('error', reject);
    req.on('timeout', () => { req.destroy(); reject(new Error('timeout')); });
  });
}

// ── Platform ──────────────────────────────────────────────────────────────────

class SolarPlatform {
  constructor(log, config, api) {
    this.log        = log;
    this.config     = config || {};
    this.api        = api;
    this.proxyUrl   = config.proxyUrl || 'http://localhost:5550';
    this.accessories = [];

    this.log(`Solar PVS Platform starting, proxy: ${this.proxyUrl}`);

    if (api) {
      api.on('didFinishLaunching', () => this.didFinishLaunching());
    }
  }

  configureAccessory(accessory) {
    this.accessories.push(accessory);
  }

  didFinishLaunching() {
    this.log('Setting up Solar accessories...');
    this.setupAccessories();
    this.startPolling();
  }

  setupAccessories() {
    const toAdd = [];

    // Helper to find or create accessory
    const getOrCreate = (name, uuidSuffix) => {
      const uuid = UUIDGen.generate(PLUGIN_NAME + uuidSuffix);
      let acc = this.accessories.find(a => a.UUID === uuid);
      if (!acc) {
        acc = new PlatformAccessory(name, uuid);
        toAdd.push(acc);
        this.accessories.push(acc);
      }
      acc.displayName = name;
      return acc;
    };

    // Solar Output — Light Sensor (watts as lux)
    const solar = getOrCreate('Solar Output', 'solar-output');
    solar.getService(Service.AccessoryInformation)
      .setCharacteristic(Characteristic.Manufacturer, 'SunPower')
      .setCharacteristic(Characteristic.Model, 'PVS5')
      .setCharacteristic(Characteristic.SerialNumber, 'solar-output');
    let solarSvc = solar.getService(Service.LightSensor) ||
                   solar.addService(Service.LightSensor);
    this.solarLux = solarSvc.getCharacteristic(Characteristic.CurrentAmbientLightLevel);
    this.solarLux.setValue(0.0001);

    // Accumulated Energy — Light Sensor (kWh as lux)
    const energy = getOrCreate('Accumulated Energy', 'accumulated-energy');
    energy.getService(Service.AccessoryInformation)
      .setCharacteristic(Characteristic.Manufacturer, 'SunPower')
      .setCharacteristic(Characteristic.Model, 'PVS5')
      .setCharacteristic(Characteristic.SerialNumber, 'accumulated-energy');
    let energySvc = energy.getService(Service.LightSensor) ||
                    energy.addService(Service.LightSensor);
    this.energyLux = energySvc.getCharacteristic(Characteristic.CurrentAmbientLightLevel);
    this.energyLux.setValue(0.0001);

    // System Voltage — Light Sensor (volts as lux)
    const voltage = getOrCreate('System Voltage', 'system-voltage');
    voltage.getService(Service.AccessoryInformation)
      .setCharacteristic(Characteristic.Manufacturer, 'SunPower')
      .setCharacteristic(Characteristic.Model, 'PVS5')
      .setCharacteristic(Characteristic.SerialNumber, 'system-voltage');
    let voltageSvc = voltage.getService(Service.LightSensor) ||
                     voltage.addService(Service.LightSensor);
    this.voltageLux = voltageSvc.getCharacteristic(Characteristic.CurrentAmbientLightLevel);
    this.voltageLux.setValue(0.0001);

    // Panel Alert — Motion Sensor
    const alert = getOrCreate('Panel Alert', 'panel-alert');
    alert.getService(Service.AccessoryInformation)
      .setCharacteristic(Characteristic.Manufacturer, 'SunPower')
      .setCharacteristic(Characteristic.Model, 'PVS5')
      .setCharacteristic(Characteristic.SerialNumber, 'panel-alert');
    let alertSvc = alert.getService(Service.MotionSensor) ||
                   alert.addService(Service.MotionSensor);
    this.alertMotion = alertSvc.getCharacteristic(Characteristic.MotionDetected);
    this.alertMotion.setValue(false);

    // Panel temperature sensors
    this.panelTemps = {};
    for (let num = 1; num <= 15; num++) {
      const panel = getOrCreate(`Panel ${num} Temp`, `panel-temp-${num}`);
      panel.getService(Service.AccessoryInformation)
        .setCharacteristic(Characteristic.Manufacturer, 'SunPower')
        .setCharacteristic(Characteristic.Model, 'Microinverter')
        .setCharacteristic(Characteristic.SerialNumber, `panel-${num}`);
      let tempSvc = panel.getService(Service.TemperatureSensor) ||
                    panel.addService(Service.TemperatureSensor);
      this.panelTemps[num] = tempSvc.getCharacteristic(Characteristic.CurrentTemperature);
      this.panelTemps[num].setValue(20);
    }

    if (toAdd.length > 0) {
      this.api.registerPlatformAccessories(PLUGIN_NAME, PLATFORM_NAME, toAdd);
      this.log(`Registered ${toAdd.length} new accessories`);
    }
  }

  async poll() {
    try {
      // Get settings for PVS credentials
      const settings = await fetchJSON(`${this.proxyUrl}/settings`);
      const pvs_ip   = settings.pvs_ip   || '192.168.1.44';
      const pvs_user = settings.pvs_user || 'ssm_owner';
      const pvs_pass = settings.pvs_pass || '';

      // Fetch devices
      const devices_url = `${this.proxyUrl}/devices?ip=${pvs_ip}&user=${pvs_user}&pass=${encodeURIComponent(pvs_pass)}`;
      const data = await fetchJSON(devices_url);
      const devices = data.devices || [];

      const EXCLUDED = new Set(['450051739003329','450051739006552']);
      const SERIAL_TO_PANEL = {
        '414051706005940':1, '450051739005667':2,  '450051739005910':3,
        '450051739006248':4, '450051739006249':5,  '450051739006250':6,
        '450051739006270':7, '450051739006273':8,  '450051739006370':9,
        '414051706005202':10,'450051739006553':11, '450051739006772':12,
        '450051740000048':13,'450051740000149':14, '450051740000530':15,
      };

      const inverters = devices.filter(d =>
        d.TYPE === 'SOLARBRIDGE' && !EXCLUDED.has(d.SERIAL));
      const meterP = devices.find(d => d.TYPE === 'PVS5-METER-P');

      // Production
      const meterKw = parseFloat(meterP?.p_3phsum_kw || 0);
      const invSum  = inverters.reduce((s,i) => s + parseFloat(i.p_3phsum_kw||0), 0);
      const prodKw  = meterKw > 0.05 ? meterKw : invSum;
      const prodW   = prodKw * 1000;

      // Voltage
      const vacs = inverters.map(i => parseFloat(i.vln_3phavg_v||0)).filter(v => v > 0);
      const voltage = vacs.length ? vacs.reduce((a,v)=>a+v,0)/vacs.length : 0;

      // Accumulated
      let accKwh = 0;
      try {
        const acc = await fetchJSON(`${this.proxyUrl}/accumulated`);
        accKwh = acc.accumulated_kwh || 0;
      } catch(e) {}

      // Alerts
      let alertCount = 0;
      try {
        const alerts = await fetchJSON(`${this.proxyUrl}/alerts`);
        alertCount = (alerts.alerts || []).length;
      } catch(e) {}

      // Update characteristics
      this.solarLux.setValue(Math.max(0.0001, Math.round(prodW * 10) / 10));
      this.energyLux.setValue(Math.max(0.0001, Math.round(accKwh * 10) / 10));
      this.voltageLux.setValue(Math.max(0.0001, Math.round(voltage * 10) / 10));
      this.alertMotion.setValue(alertCount > 0);

      // Panel temps
      inverters.forEach(inv => {
        const num = SERIAL_TO_PANEL[inv.SERIAL];
        if (num && this.panelTemps[num]) {
          const temp = parseFloat(inv.t_htsnk_degc || 20);
          this.panelTemps[num].setValue(Math.round(temp * 10) / 10);
        }
      });

      this.log(`Updated: ${prodKw.toFixed(3)}kW, ${accKwh.toFixed(1)}kWh, ${voltage.toFixed(0)}V, ${alertCount} alerts`);

    } catch(e) {
      this.log.error(`Poll failed: ${e.message}`);
    }
  }

  startPolling() {
    this.poll();
    setInterval(() => this.poll(), POLL_INTERVAL);
  }
}
