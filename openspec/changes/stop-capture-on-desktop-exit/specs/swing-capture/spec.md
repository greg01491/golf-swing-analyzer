## ADDED Requirements

### Requirement: Stop capture on desktop exit

The analyzer SHALL stop accepting triggers and acquiring microphone and camera input when the operator closes the main desktop window or quits the app, regardless of which process started the backend.

#### Scenario: Close while armed

- **WHEN** the operator closes the main window while listening is armed
- **THEN** the microphone and both cameras are released
- **AND** subsequent sounds do not create sessions
- **AND** a later launch does not resume listening without an explicit arm action

#### Scenario: Quit during preview or manual capture

- **WHEN** the operator quits while cameras are running but listening is not armed
- **THEN** camera buffering stops and any open microphone is released
- **AND** pending preview or trigger requests from the closing window do not restart acquisition

#### Scenario: Reuse an existing backend

- **WHEN** the desktop closes after connecting to an independently started analyzer backend
- **THEN** that backend stays available with `running` and `armed` both false, no camera health entries and no microphone level
- **AND** a later explicit request can start capture again

#### Scenario: Close with an app-launched backend

- **WHEN** the desktop closes after launching its own backend
- **THEN** the app ends that backend after capture cleanup without terminating unrelated processes

#### Scenario: Stop cannot be confirmed

- **WHEN** the desktop cannot confirm capture has stopped within a bounded wait
- **THEN** the operator receives a visible warning that the devices may still be active
- **AND** the failure is logged without treating an unconfirmed stop as success

#### Scenario: Minimize or change tabs

- **WHEN** the operator minimizes the window or switches tabs without closing it
- **THEN** that action does not disarm listening or cancel a swing

### Requirement: Preserve only complete clips at desktop shutdown

The analyzer SHALL stop camera acquisition without waiting for additional post-impact frames and SHALL preserve complete footage and previously saved sessions.

#### Scenario: Still waiting for a camera at shutdown

- **WHEN** at least one camera lacks the end of the required capture window at shutdown
- **THEN** the unfinished swing is cancelled without waiting for further frames
- **AND** no partial session is written, published or submitted for processing

#### Scenario: Footage already collected

- **WHEN** all camera buffers have supplied the required window but saving is still in progress at shutdown
- **THEN** the complete clip can finish saving once without keeping the devices active
- **AND** no previously saved session is changed or removed by shutdown
