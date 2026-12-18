# Notes

## OCR Workflow

1. Why are Odometer-only photos not attached to the fuel record? Is this in terms of image processing? As in the Odom-Only photos are processed seperately? Or in the sense that these photos are thrown out? If it is the latter, we need to revise and edit the process such that the photos are kept and added into the fuel record. Part of the idea is to automate the process of logging fuel-ups and while we have the receiept, why not also add the image(s) to the fuel record????

2. Lets improve the local text recognition. I will go through and find the more optimal settings for the OCR Model. Need to research what modes '6 and 11' are and how they process the image. I can also go though different modes and settings on the model locally to improve this.

3. If the result of the OCR is uncertain, why is the record not retried automatically? Cant the docker bot automatically do this? I will look into this.

4. How can we get around these known limits? Can we apply fiters and regression(s) and other geometry/math altering principles to help the image be better read???

5. Knowing how the OCR model works now, can we sort of 'train' the model based on incorrect readings that are then corrected by the user? Sort of like an AI Model....

6. Mileage is absent on gas receipts or is written at the top with the car name attached to it. For Example, Nik writes 'Passport' with the mileage written on the top of his reciepts and will often include a picture of the odometer with the previous tank's MPG and miles driven. It can also help in determinting if the tank was filled up partially or fully as the ODOM photo often includes the fuel gauge as well.

## Fuel Records

1. With subsequent/duplicate fuel records, how can we work to fix this? We can use the data of the currently applicable log. Check first if the car in question has had a record on a given date and time. More often then not, the date is not asked for. This needs to be fixed in both the OCR model and the Lube Logger API side of this. Then we reference for any entries matching that specific car and the mileage/total/unit cost/odometer, etc. if any 2 given fields match other then date and car, check the other fields for matching values within a certain error range. If they match with less then 1% accuracy total, the the record is most likely a duplicate. Discard this and prompt the user as such.
