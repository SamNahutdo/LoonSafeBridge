#include <AFMotor.h>
#include <SoftwareSerial.h>

// Motor connections
AF_DCMotor leftMotor(1);   // M1
AF_DCMotor rightMotor(2);  // M2

// HC-05: Arduino RX = D2, TX = A0
SoftwareSerial bluetooth(2, A0);

#define MOTOR_SPEED 255

// Adjust this based on your bridge mechanism
#define MOTOR_MOVE_TIME 2000

unsigned long motorStartTime = 0;
bool motorRunning = false;

char currentMotion = 'S';

void setup() {
  Serial.begin(9600);       // USB connection to Python
  bluetooth.begin(9600);    // HC-05 Bluetooth

  leftMotor.setSpeed(MOTOR_SPEED);
  rightMotor.setSpeed(MOTOR_SPEED);

  stopCar();

  Serial.println("BRIDGE SYSTEM READY");
}

void loop() {

  // Commands from Python through USB
  if (Serial.available()) {
    processCommand(Serial.read());
  }

  // Commands from Bluetooth controller
  if (bluetooth.available()) {
    processCommand(bluetooth.read());
  }

  // Automatically stop motors after movement duration
  if (motorRunning &&
      millis() - motorStartTime >= MOTOR_MOVE_TIME) {
    stopCar();
  }
}

void processCommand(char command) {

  switch (command) {

    case 'F':
    case 'f':
      forward();
      break;

    case 'B':
    case 'b':
    case 'L':
    case 'l':
    case 'R':
    case 'r':
      backward();
      break;

    case 'S':
    case 's':
      stopCar();
      break;
  }
}

void startMovement() {
  motorStartTime = millis();
  motorRunning = true;
}

void forward() {
  leftMotor.run(FORWARD);
  rightMotor.run(FORWARD);

  currentMotion = 'F';
  startMovement();
}

void backward() {
  leftMotor.run(BACKWARD);
  rightMotor.run(BACKWARD);

  currentMotion = 'B';
  startMovement();
}

void stopCar() {
  leftMotor.run(RELEASE);
  rightMotor.run(RELEASE);

  currentMotion = 'S';
  motorRunning = false;
}
