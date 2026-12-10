'use strict';
/**
 * MiroTalk SFU minimal podcast UI profile (server-side CommonJS).
 * Copy next to MiroTalk's app/src/config.js and append to that config:
 *   module.exports = require('./mirotalk-podcast-config')(module.exports);
 * Apply only to an instance dedicated to Open Podcast: affects all its rooms.
 * Interface controls are not a replacement for server-side authorization.
 * Schema checked against upstream public/js/Rules.js (SFU main).
 */
module.exports = function podcastConfig(config) {
  const buttons = config?.ui?.buttons;
  if (!buttons?.main || !buttons?.settings) {
    throw new Error('MiroTalk SFU ui.buttons schema missing; check your SFU version before applying the podcast profile.');
  }
  const enabled = {
    main: new Set(['hideMeButton', 'fullScreenButton', 'startAudioButton',
      'startVideoButton', 'swapCameraButton', 'aboutButton', 'exitButton']),
    producerVideo: new Set(['videoMirrorButton', 'pinVideoButton', 'fullScreenButton', 'audioVolumeInput']),
    consumerVideo: new Set(['videoMirrorButton', 'pinVideoButton', 'fullScreenButton', 'audioVolumeInput']),
    videoOff: new Set(['pinVideoButton', 'audioVolumeInput'])
  };
  // Whitelist existing boolean flags, including future added groups: no recording,
  // whiteboard, chat, file sharing, polls, editor, transcription or screen sharing.
  for (const [group, flags] of Object.entries(buttons)) {
    if (!flags || typeof flags !== 'object' || Array.isArray(flags)) continue;
    for (const [key, value] of Object.entries(flags)) {
      if (typeof value === 'boolean') flags[key] = !!enabled[group]?.has(key);
    }
  }
  // Keep attribution visible. Device selectors live beside the mic/camera controls;
  // the general Settings drawer is intentionally hidden (contains unrelated features).
  buttons.main.aboutButton = true;
  buttons.main.settingsButton = false;
  buttons.main.whiteboardButton = false;
  buttons.main.chatButton = false;
  buttons.main.startScreenButton = false;
  buttons.settings.micOptionsButton = true;
  buttons.settings.keyboardShortcuts = false;
  buttons.settings.tabRecording = false;
  return config;
};
